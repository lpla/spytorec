"""Regression checks for the PCM/FLAC path; run with unittest discover."""

import configparser
import importlib.util
import io
from pathlib import Path
import queue
import shutil
import subprocess
import tempfile
import threading
import time
import unittest
from unittest.mock import patch

import numpy as np
from rich.console import Console


spec = importlib.util.spec_from_file_location(
    'spytorec', Path(__file__).resolve().parents[1] / 'SpytoRec_v8.0.0.py'
)
rec = importlib.util.module_from_spec(spec)
spec.loader.exec_module(rec)


class RecordingTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.config = configparser.ConfigParser(interpolation=None)
        self.config.read_dict(rec.DEFAULT_CONFIG)
        self.config['Recording']['output_directory'] = str(self.root / 'out')
        self.config['Diagnostics']['enable_logging'] = 'false'
        self.config['Webhooks']['notify_on_session_end'] = 'false'
        self.config['Debug']['watchdog_enabled'] = 'false'
        self.console_output = io.StringIO()
        for name, value in {
            'cfg': self.config,
            'CONFIG_FILE_PATH': self.root / 'config.ini',
            'LOCK_FILE_PATH': self.root / 'spyto.lock',
            'console': Console(file=self.console_output, width=100),
            'audio_writer_error': None,
            'audio_queue_drops': 0,
            'stop_event': threading.Event(),
            'current_state': rec.STATE_INIT,
            'ffmpeg_process': None,
            'active_monitor_stream': None,
            'audio_writer_thread': None,
            'audio_writer_queue': None,
            'failed_recordings': [],
        }.items():
            patcher = patch.object(rec, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)
        self.track = {
            'id': 'test', 'name': 'Silence [live]', 'type': 'track',
            'artists': [{'name': 'Test artist'}],
            'album': {'name': 'Test album', 'release_date': None, 'images': []},
            'duration_ms': 1000, 'track_number': 1,
        }

    def encode(self, pcm, rate=44100):
        if not shutil.which('ffmpeg'):
            self.skipTest('FFmpeg is required for audio integration checks')
        path = self.root / '.tmp_test.flac'
        subprocess.run(
            ['ffmpeg', '-v', 'error', '-y', '-f', 'f32le', '-ar', str(rate),
             '-ac', '2', '-i', 'pipe:0', *rec.get_encoding_args('flac'), str(path)],
            input=pcm.astype('<f4').tobytes(), check=True, capture_output=True,
        )
        return path

    def test_flac_preserves_every_24bit_sample(self):
        # Include the extremes, LSB differences, independent channels and silence.
        samples = np.random.default_rng(42).integers(-8388608, 8388608, (44100, 2), dtype=np.int32)
        samples[:4] = [[-8388608, 8388607], [1, -1], [0, 0], [65537, -65537]]
        path = self.encode(samples.astype(np.float32) / 8388608)
        info = rec.FLAC(path).info
        self.assertEqual((info.sample_rate, info.bits_per_sample, info.channels), (44100, 24, 2))
        decoded = subprocess.run(
            ['ffmpeg', '-v', 'error', '-xerror', '-i', str(path), '-f', 's32le', 'pipe:1'],
            check=True, capture_output=True,
        ).stdout
        restored = np.frombuffer(decoded, dtype='<i4').reshape(-1, 2)
        np.testing.assert_array_equal(restored, samples * 256)

    def test_resampling_preserves_duration_and_pitch(self):
        t = np.arange(96000) / 48000
        tone = 0.5 * np.sin(2 * np.pi * 1000 * t)
        path = self.encode(np.column_stack([tone, tone]), rate=48000)
        self.assertAlmostEqual(rec.FLAC(path).info.length, 2.0, places=5)
        decoded = subprocess.run(
            ['ffmpeg', '-v', 'error', '-i', str(path), '-f', 'f32le', 'pipe:1'],
            capture_output=True, check=True,
        ).stdout
        samples = np.frombuffer(decoded, dtype='<f4').reshape(-1, 2)
        peak_hz = np.argmax(abs(np.fft.rfft(samples[:, 0]))) * 44100 / len(samples)
        self.assertAlmostEqual(peak_hz, 1000, places=1)

    @unittest.skipUnless(shutil.which('ffmpeg'), 'FFmpeg required')
    def test_silent_flac_grows_before_capture_is_closed(self):
        # Highly compressible silence must not look like a stalled file to the
        # watchdog while encoded packets sit in FFmpeg's output buffer.
        path = self.root / 'streaming.flac'
        proc = subprocess.Popen(
            ['ffmpeg', '-v', 'error', '-y', '-f', 'f32le', '-ar', '44100',
             '-ac', '2', '-i', 'pipe:0', *rec.get_encoding_args('flac'), str(path)],
            stdin=subprocess.PIPE, stderr=subprocess.PIPE,
        )
        silence = np.zeros((44100, 2), dtype='<f4').tobytes()
        try:
            proc.stdin.write(silence)
            proc.stdin.flush()
            deadline = time.monotonic() + 3
            while not path.exists() and time.monotonic() < deadline:
                time.sleep(0.01)
            time.sleep(0.1)
            first_size = path.stat().st_size
            proc.stdin.write(silence)
            proc.stdin.flush()
            deadline = time.monotonic() + 3
            while path.stat().st_size <= first_size and time.monotonic() < deadline:
                time.sleep(0.01)
            self.assertGreater(path.stat().st_size, first_size)
        finally:
            proc.stdin.close()
            proc.wait(timeout=5)
            proc.stderr.close()
        self.assertEqual(proc.returncode, 0)

    def test_small_silent_flac_is_valid_and_tagged(self):
        path = self.encode(np.zeros((44100, 2), dtype=np.float32))
        rec.FLAC(path).save(padding=lambda _info: 0)
        self.assertLess(path.stat().st_size, 8192)
        result = rec.finalize(path, self.root / 'out', self.track, '{title}')
        self.assertTrue(result['ok'])
        final = next((self.root / 'out').rglob('*.flac'))
        self.assertEqual(rec.FLAC(final)['title'], ['Silence [live]'])

    def test_partial_does_not_block_a_complete_recording(self):
        path = self.encode(np.zeros((44100, 2), dtype=np.float32))
        self.track['duration_ms'] = 30000
        result = rec.finalize(path, self.root / 'out', self.track, '{title}')
        self.assertTrue(result['ok'])
        self.assertTrue(result['path'].endswith('.partial.flac'))
        _, predicted = rec.get_final_path(self.root / 'out', self.track, '{title}')
        self.assertFalse(predicted.exists())

    def test_capture_loss_keeps_original_for_recovery(self):
        path = self.encode(np.zeros((44100, 2), dtype=np.float32))
        rec.audio_queue_drops = 1
        with self.assertLogs(level='ERROR'):
            result = rec.finalize(path, self.root / 'out', self.track, '{title}')
        self.assertFalse(result['ok'])
        self.assertTrue(path.exists())

    def test_tag_failure_keeps_original_for_recovery(self):
        path = self.encode(np.zeros((44100, 2), dtype=np.float32))
        with patch.object(rec.FLAC, 'save', side_effect=OSError('disk full')):
            with self.assertLogs(level='ERROR'):
                result = rec.finalize(path, self.root / 'out', self.track, '{title}')
        self.assertFalse(result['ok'])
        self.assertTrue(path.exists())

    def test_input_overflow_is_reported(self):
        rec.audio_writer_queue = queue.Queue()
        rec.recording_audio_callback(np.zeros((128, 2), dtype=np.float32), 128, None, 'input overflow')
        self.assertIn('input overflow', rec.audio_writer_error)

    def test_right_channel_sample_peak_is_measured(self):
        pcm = np.zeros((1024, 2), dtype=np.float32)
        pcm[0, 1] = 1.0
        rec.peak_l = rec.peak_r = 0.0
        rec.live_monitor_callback(pcm, 1024, None, None)
        self.assertEqual(rec.peak_r, 1.0)
        self.assertIn('Clipping', rec.get_health_indicator(max(rec.peak_l, rec.peak_r)))

    def test_capture_prefers_44100_and_limits_channels_to_stereo(self):
        with patch.object(rec.sd, 'check_input_settings') as check:
            self.assertEqual(rec.get_capture_settings(3, 48000, 8), (44100, 2))
            self.assertEqual(check.call_args.kwargs['channels'], 2)

    def test_capture_falls_back_to_supported_native_rate(self):
        with patch.object(rec.sd, 'check_input_settings', side_effect=[rec.sd.PortAudioError('unsupported'), None]):
            self.assertEqual(rec.get_capture_settings(3, 48000, 2), (48000, 2))

    def test_resume_from_idle_can_enter_recording_state(self):
        rec.current_state = rec.STATE_IDLE
        self.assertTrue(rec.set_state(rec.STATE_RECORDING))

    @unittest.skipUnless(shutil.which('ffmpeg'), 'FFmpeg required')
    def test_portable_formats_still_encode(self):
        pcm = np.random.default_rng(3).uniform(-0.2, 0.2, (44100, 2)).astype('<f4')
        for fmt, reader in [('m4a', rec.MP4), ('mp3', rec.MP3)]:
            with self.subTest(format=fmt):
                path = self.root / f'portable.{fmt}'
                encoder = rec.select_aac_encoder() if fmt == 'm4a' else None
                subprocess.run(
                    ['ffmpeg', '-v', 'error', '-y', '-f', 'f32le', '-ar', '44100',
                     '-ac', '2', '-i', 'pipe:0', *rec.get_encoding_args(fmt, aac_encoder=encoder), str(path)],
                    input=pcm.tobytes(), check=True, capture_output=True,
                )
                info = reader(path).info
                self.assertEqual(info.channels, 2)
                self.assertEqual(info.sample_rate, 44100)
                self.assertGreater(info.bitrate, 310000)
                subprocess.run(
                    ['ffmpeg', '-v', 'error', '-xerror', '-i', str(path), '-f', 'null', '-'],
                    check=True, capture_output=True,
                )

    def test_configuration_accepts_percent_and_defaults_to_flac(self):
        self.config['Recording']['output_directory'] = '100% music'
        with rec.CONFIG_FILE_PATH.open('w') as stream:
            self.config.write(stream)
        loaded = rec.load_config()
        self.assertEqual(loaded['Recording']['output_directory'], '100% music')
        self.assertEqual(loaded['Recording']['output_format'], 'flac')

    @unittest.skipUnless(shutil.which('ffmpeg'), 'FFmpeg required')
    def test_quit_during_recording_flushes_and_finalizes(self):
        self.run_recording_loop(album_session=False)

    @unittest.skipUnless(shutil.which('ffmpeg'), 'FFmpeg required')
    def test_album_records_next_song_and_stops_before_other_album(self):
        self.run_recording_loop(album_session=True)

    def run_recording_loop(self, album_session):
        # Run the real main loop and FFmpeg; replace only external playback,
        # keyboard and physical audio with a paced stereo input.
        device = {'name': rec.PREFERRED_INPUT_NAME, 'max_input_channels': 8, 'default_samplerate': 48000}
        self.track['duration_ms'] = 30000
        track = self.track
        second = dict(track, id='second', name='Second song', track_number=2)
        other = dict(track, id='other', album={'name': 'Different album'})
        mixed = dict(track, id=second['id'], track_number=2)
        playing = iter(
            [track, track, track, mixed, second, second, second, other, other]
            if album_session else [track, track, track]
        )
        paused = []

        class FakeSpotify(rec.MacOSSpotifyClient):
            def current_playback(self):
                item = next(playing, other)
                return {'is_playing': True, 'item': item, 'progress_ms': 0}

            def pause(self):
                paused.append(True)

            def play(self):
                pass

            def seek(self, _seconds):
                pass

        class FakeStream:
            def __init__(self, **kwargs):
                self.callback = kwargs['callback']
                self.channels = kwargs['channels']
                self.done = threading.Event()

            def start(self):
                def produce():
                    while not self.done.is_set():
                        self.callback(np.zeros((441, self.channels), dtype=np.float32), 441, None, None)
                        time.sleep(0.01)
                self.worker = threading.Thread(target=produce)
                self.worker.start()

            def stop(self):
                self.done.set()
                self.worker.join()

            def close(self):
                pass

        keyboard = unittest.mock.Mock()
        keyboard.kbhit.return_value = not album_session
        keyboard.getch.return_value = 'q'
        self.config['Recording']['ffmpeg_name'] = rec.PREFERRED_INPUT_NAME
        with patch.object(rec, 'load_config', return_value=self.config), \
             patch.object(rec, 'KBHit', return_value=keyboard), \
             patch.object(rec, 'MacOSSpotifyClient', FakeSpotify), \
             patch.object(rec.sd, 'query_devices', return_value=[device]), \
             patch.object(rec.sd, 'check_input_settings'), \
             patch.object(rec.sd, 'InputStream', FakeStream), \
             patch.object(rec.sys, 'platform', 'darwin'), \
             patch.object(rec.sys, 'argv', ['spytorec', '--album', 'Test album'] if album_session else ['spytorec']), \
             patch.object(rec.sys.stdin, 'isatty', return_value=False):
            rec.main()
        files = list((self.root / 'out').rglob('*.flac'))
        self.assertEqual(len(files), 2 if album_session else 1)
        if album_session:
            self.assertEqual({file.parent.name for file in files}, {'Test album'})
            self.assertEqual({rec.FLAC(file)['title'][0] for file in files}, {track['name'], second['name']})
            self.assertEqual(len(paused), 3)
        for file in files:
            self.assertTrue(file.name.endswith('.partial.flac'))
            self.assertEqual(rec.FLAC(file).info.bits_per_sample, 24)
        self.assertIsNone(rec.ffmpeg_process)
        self.assertIsNone(rec.audio_writer_thread)
        self.assertFalse(list((self.root / 'out').rglob('.tmp_*')))

    def test_spotify_stopped_without_track(self):
        with patch.object(rec.MacOSSpotifyClient, '_run_jxa', return_value='{"state": "stopped"}'):
            self.assertIsNone(rec.MacOSSpotifyClient().current_playback())

    def test_spotify_ignores_non_music_items(self):
        with patch.object(rec.MacOSSpotifyClient, '_run_jxa', return_value='{"spotifyUrl": "spotify:episode:test"}'):
            self.assertIsNone(rec.MacOSSpotifyClient().current_playback())

    def test_spotify_transition_does_not_finalize_on_inconsistent_snapshot(self):
        with patch.object(rec.MacOSSpotifyClient, '_run_jxa', return_value='{"unstable": true}'):
            self.assertEqual(rec.MacOSSpotifyClient().current_playback(), {'unstable': True})

    def test_spotify_album_artists_and_disc_are_saved_to_flac(self):
        snapshot = (
            '{"state":"playing","spotifyUrl":"spotify:track:abc","name":"Title",'
            '"artist":"Track Artist","album":"Album","albumArtist":"Artist A| Artist B",'
            '"trackNumber":4,"discNumber":2,"duration":1000}'
        )
        with patch.object(rec.MacOSSpotifyClient, '_run_jxa', return_value=snapshot):
            track = rec.MacOSSpotifyClient().current_playback()['item']
        path = self.encode(np.zeros((44100, 2), dtype=np.float32))
        result = rec.finalize(path, self.root / 'out', track, '{title}')
        self.assertTrue(result['ok'])
        audio = rec.FLAC(next((self.root / 'out').rglob('*.flac')))
        self.assertEqual(audio['artist'], ['Track Artist'])
        self.assertEqual(audio['albumartist'], ['Artist A', 'Artist B'])
        self.assertEqual(audio['discnumber'], ['2'])
        self.assertEqual(audio['tracknumber'], ['04'])
        self.assertNotIn('date', audio)


if __name__ == '__main__':
    unittest.main()
