import subprocess
import unittest

import numpy as np

import test_recording

rec = test_recording.rec


class FlacBoundaryTests(unittest.TestCase):
    setUp = test_recording.RecordingTests.setUp
    encode = test_recording.RecordingTests.encode

    def test_track_clock_accounts_for_preroll_and_rejects_seek(self):
        clock = rec.CaptureTrackClock(48000)
        clock.observe(1000, 72000)
        clock.observe(2000, 120480)
        clock.observe(3000, 167520)
        self.assertEqual(clock.end_sample(200000, 44100), round(200.5 * 44100))
        clock.observe(67000, 215520)
        self.assertIsNone(clock.end_sample(200000, 44100))

    def test_flac_cut_preserves_pcm_and_drops_next_song(self):
        rate = 44100
        samples = np.zeros((3 * rate, 2), dtype=np.int32)
        samples[rate // 2:rate * 3 // 2] = [65537, -65537]
        samples[rate * 7 // 4:] = [-111111, 111111]
        source = self.encode(samples.astype(np.float32) / 8388608)
        audio = rec.FLAC(source)
        audio['title'] = 'Prefix'
        audio.save()
        cut = rec.find_flac_end(source, audio.info, round(rate * 1.8), 'ffmpeg')
        self.assertGreaterEqual(cut, rate * 3 // 2)
        self.assertLessEqual(cut, rate * 7 // 4)
        target = self.root / 'trimmed.flac'
        rec.write_flac_prefix(source, target, cut)
        self.assertEqual(rec.FLAC(target)['title'], ['Prefix'])
        decoded = rec.decode_flac_slice(target, 0, cut, 2, 'ffmpeg')
        np.testing.assert_array_equal(decoded, samples[:cut] * 256)

    def test_flac_finalization_caps_continuous_gapless_recordings(self):
        rate = 44100
        samples = np.full((rate * 2, 2), 0.125, dtype=np.float32)
        samples[rate + rate // 4:] = -0.125
        source = self.encode(samples)
        cut = rate + rate // 4
        result = rec.finalize(source, self.root / 'out', self.track, '{title}', flac_end_sample=cut)
        self.assertTrue(result['ok'])
        target = next((self.root / 'out').rglob('*.flac'))
        self.assertEqual(rec.FLAC(target).info.total_samples, cut)
        subprocess.run(['ffmpeg', '-v', 'error', '-xerror', '-i', str(target), '-f', 'null', '-'], check=True)


if __name__ == '__main__':
    unittest.main()
