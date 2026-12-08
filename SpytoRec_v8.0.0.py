#!/usr/bin/env python3
"""
SpytoRec V8.0.0
================================================================================
WHAT IT DOES:
    Records Spotify audio streams in real-time to high-quality FLAC files with
    automatic track detection, file tagging, and album art embedding.

KEY FUNCTIONS:
    • Automatically detects when Spotify starts/stops playing
    • Records each track as a separate FLAC file
    • Tags files with artist, album, title, track number, and year
    • Downloads and embeds album artwork
    • Real-time audio level meters with clipping detection
    • Auto-switches recording between tracks seamlessly
    • Monitors audio health (stereo/mono, signal strength)
    • Recovers from errors automatically
    • Cross-platform (Windows/Linux/macOS)

TECHNICAL HIGHLIGHTS:
    • Uses FFmpeg for high-quality FLAC encoding (16/24/32-bit, up to 96kHz)
    • Spotify API for track metadata and playback state
    • Real-time audio analysis with sounddevice
    • Rich terminal UI with live meters and progress bars
    • Thread-safe state machine with error recovery
    • Watchdog monitoring for process health

REMOVED (for stability):
    • BPM/Key analysis (was unstable)
    • MusicBrainz metadata (unreliable)
    • DSP analysis threads (performance overhead)

Author: @Darkphoenix
GitHub: https://github.com/Danidukiyu
Version: 8.0.0

Contributors:
    • @electrodics-ship-it — contributed the V8.0.0 optimized build (issue #6):
      real-time audio metering, state machine, watchdog, rotating logs,
      24-bit FLAC support, and cross-platform improvements.

License:
    This project is licensed under the MIT License.
    Refer to the LICENSE file in the repository for full details.

Disclaimer:
    This script is intended for personal, private use only. Users are solely
    responsible for ensuring their use complies with all applicable laws and
    Spotify's Terms of Service regarding content recording.
"""

import os
import sys
import time
import argparse
import subprocess
import re
import json
import queue
import uuid
from collections import deque
import threading
import configparser
import logging
import platform
import signal
import shutil
import atexit
from contextlib import contextmanager
from logging.handlers import RotatingFileHandler
from pathlib import Path
from typing import Optional, Dict, Any, Tuple, List, Union

# --- Dependency Check ---
try:
    import requests
    import sounddevice as sd
    import numpy as np
    from mutagen.flac import FLAC, Picture
    from mutagen.mp3 import MP3
    from mutagen.id3 import ID3, TIT2, TPE1, TPE2, TALB, TYER, TRCK, TPOS, APIC
    from mutagen.mp4 import MP4, MP4Cover
    from spotipy import Spotify
    from spotipy.oauth2 import SpotifyOAuth
    from spotipy.exceptions import SpotifyException
    from rich.console import Console
    from rich.panel import Panel
    from rich.text import Text
    from rich.live import Live
    from rich.table import Table
    from rich.progress_bar import ProgressBar
    from rich.markup import escape
except ImportError as e:
    print(f"CRITICAL: Missing library: {e}\nPlease install required packages: pip install sounddevice numpy mutagen spotipy rich requests")
    sys.exit(1)

# Platform-specific imports
if os.name == 'nt':
    import msvcrt
    try:
        import win32file
        import win32con
        import pywintypes
        HAS_WIN32 = True
    except ImportError:
        HAS_WIN32 = False
else:
    import fcntl
    import termios
    import tty
    import select
    HAS_WIN32 = False

class KBHit:
    """Cross-platform keyboard listener."""
    def __init__(self):
        self.enabled = sys.stdin.isatty()
        if self.enabled and os.name != 'nt':
            self.fd = sys.stdin.fileno()
            self.old_term = termios.tcgetattr(self.fd)
            
    def set_normal_term(self):
        if self.enabled and os.name != 'nt':
            termios.tcsetattr(self.fd, termios.TCSAFLUSH, self.old_term)

    def set_cbreak(self):
        if self.enabled and os.name != 'nt':
            tty.setcbreak(self.fd)

    def kbhit(self):
        if not self.enabled:
            return False
        if os.name == 'nt':
            return msvcrt.kbhit()
        else:
            dr,dw,de = select.select([sys.stdin], [], [], 0)
            return dr != []

    def getch(self):
        if os.name == 'nt':
            c = msvcrt.getch()
            try:
                return c.decode('utf-8').lower()
            except Exception:
                return ''
        else:
            return sys.stdin.read(1).lower()

# --- Global Constants ---
SCRIPT_VERSION = "8.0.0"
SPOTIPY_REDIRECT_URI = 'http://127.0.0.1:8888/callback'
SPOTIPY_SCOPE = "user-read-playback-state user-read-currently-playing"
AUDIO_THRESHOLD = 0.0001
BASE_DIR = Path(__file__).resolve().parent
CONFIG_FILE_PATH = BASE_DIR / "config.ini"
LOCK_FILE_PATH = BASE_DIR / "spyto.lock"
MAX_RETRIES = 3
RETRY_DELAY = 1.0
HEARTBEAT_TIMEOUT = 5.0
FILE_STALL_TIMEOUT = 30.0
MAX_COVER_ART_BYTES = 2 * 1024 * 1024  # 2 MB safety cap for album art
M4A_SAMPLE_RATE = 44100
M4A_BITRATE = '320k'
M4A_HEADROOM_DB = -1.0
FLAC_SAMPLE_RATE = 44100
ALBUM_IDLE_TIMEOUT = 30
PREFERRED_INPUT_NAME = 'Spotify output for recordings'

console = Console()

# --- Internal State Machine Definitions ---
STATE_INIT = 'Init'
STATE_MONITORING = 'Monitoring'
STATE_SWITCHING = 'Switching Tracks'
STATE_RECORDING = 'Recording'
STATE_STOPPING = 'Stopping'
STATE_RECOVERING = 'Recovering'
STATE_ERROR = 'Error'
STATE_IDLE = 'Idle'
STATE_SKIPPED = 'Skipped'

VALID_STATE_TRANSITIONS = {
    STATE_INIT: {STATE_IDLE, STATE_ERROR},
    STATE_IDLE: {STATE_MONITORING, STATE_RECORDING, STATE_SKIPPED, STATE_ERROR},
    STATE_MONITORING: {STATE_RECORDING, STATE_SKIPPED, STATE_IDLE, STATE_ERROR},
    STATE_RECORDING: {STATE_SWITCHING, STATE_STOPPING, STATE_ERROR, STATE_RECOVERING},
    STATE_SWITCHING: {STATE_RECORDING, STATE_SKIPPED, STATE_IDLE, STATE_ERROR},
    STATE_STOPPING: {STATE_IDLE, STATE_ERROR},
    STATE_ERROR: {STATE_RECOVERING, STATE_IDLE},
    STATE_RECOVERING: {STATE_IDLE, STATE_MONITORING, STATE_ERROR},
    STATE_SKIPPED: {STATE_RECORDING, STATE_IDLE, STATE_ERROR}
}

# --- Thread-Safe Shared State ---
state_lock = threading.Lock()
meter_lock = threading.Lock()
current_state = STATE_INIT
last_error_msg = ""
failed_recordings = deque(maxlen=5)
error_count = 0
last_heartbeat = time.time()

# Audio Telemetry Globals
meter_data = {}
meter_peaks = {}
live_rms_l, live_rms_r = 0.0, 0.0
peak_l, peak_r = 0.0, 0.0
raw_l, raw_r = 0.0, 0.0
smoothed_rms_l, smoothed_rms_r = 0.0, 0.0
mono_warning_frames = 0

# Queues
metadata_queue = queue.Queue()
stop_event = threading.Event()

# Process & Stream References
watchdog_proc_ref = None
watchdog_file_ref = None
active_monitor_stream = None
audio_writer_queue = None
audio_writer_thread = None
audio_writer_error = None
audio_queue_drops = 0
audio_frames_queued = 0
current_track_id_ref = None
ffmpeg_process = None
ffmpeg_lock = threading.Lock()

# --- Platform detection for FFmpeg input format ---
def get_ffmpeg_input_format() -> str:
    """Returns the correct FFmpeg audio input format for the current platform."""
    if os.name == 'nt':
        return 'dshow'
    elif sys.platform == 'darwin':
        return 'avfoundation'
    else:
        return 'pulse'

def list_avfoundation_audio_devices(ffmpeg_path: str = 'ffmpeg') -> Dict[str, str]:
    """Return AVFoundation audio device names mapped to their FFmpeg arguments.

    PortAudio (used by sounddevice) and AVFoundation maintain independent device
    indices.  FFmpeg's AVFoundation input also does not accept an audio device
    name directly, so the current list must be queried and matched by name.
    """
    try:
        result = subprocess.run(
            [ffmpeg_path, '-hide_banner', '-f', 'avfoundation',
             '-list_devices', 'true', '-i', ''],
            capture_output=True,
            text=True,
            errors='replace',
            timeout=10
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise RuntimeError(f"Could not query AVFoundation devices: {exc}") from exc

    devices = {}
    in_audio_section = False
    for line in result.stderr.splitlines():
        if 'AVFoundation audio devices:' in line:
            in_audio_section = True
            continue
        if not in_audio_section:
            continue

        match = re.search(r'\]\s+\[(\d+)\]\s+(.+?)\s*$', line)
        if match:
            devices[match.group(2)] = f":{match.group(1)}"

    if not devices:
        raise RuntimeError("FFmpeg did not report any AVFoundation audio devices")
    return devices


def get_ffmpeg_device_arg(device_name: str, ffmpeg_path: str = 'ffmpeg') -> str:
    """Return the correctly formatted FFmpeg input device argument."""
    if os.name == 'nt':
        return f"audio={device_name}"
    elif sys.platform == 'darwin':
        if re.fullmatch(r':\d+', device_name):
            return device_name

        devices = list_avfoundation_audio_devices(ffmpeg_path)
        if device_name in devices:
            return devices[device_name]

        # Device names should normally be exact. This fallback handles harmless
        # case differences without risking a fuzzy match to the wrong input.
        folded_name = device_name.casefold()
        matches = [arg for name, arg in devices.items() if name.casefold() == folded_name]
        if len(matches) == 1:
            return matches[0]

        available = ', '.join(devices)
        raise RuntimeError(
            f"Audio device '{device_name}' was not found by FFmpeg. "
            f"Available AVFoundation inputs: {available}"
        )
    else:
        return device_name


def ffmpeg_has_encoder(ffmpeg_path: str, encoder_name: str) -> bool:
    """Return whether an audio encoder is available in the selected FFmpeg."""
    try:
        result = subprocess.run(
            [ffmpeg_path, '-hide_banner', '-encoders'],
            capture_output=True,
            text=True,
            errors='replace',
            timeout=10
        )
    except (OSError, subprocess.TimeoutExpired):
        return False

    for line in result.stdout.splitlines():
        fields = line.split()
        if len(fields) >= 2 and fields[0].startswith('A') and fields[1] == encoder_name:
            return True
    return False


def select_aac_encoder(ffmpeg_path: str = 'ffmpeg') -> str:
    """Select the best available AAC-LC encoder, preferring AudioToolbox."""
    if sys.platform == 'darwin' and ffmpeg_has_encoder(ffmpeg_path, 'aac_at'):
        return 'aac_at'
    if ffmpeg_has_encoder(ffmpeg_path, 'aac'):
        return 'aac'
    raise RuntimeError("FFmpeg does not provide an AAC encoder required for M4A output")


class MacOSSpotifyClient:
    """Small Spotify playback adapter backed by the macOS Spotify app.

    This keeps the recorder usable on macOS without Spotify developer API
    credentials. It exposes the subset of Spotipy's playback response consumed
    by the recording loop.
    """

    _PLAYBACK_SCRIPT = r'''
var spotify = Application("Spotify");
var state = String(spotify.playerState());
var track = state === "stopped" ? null : spotify.currentTrack();
function albumArtist(track) {
    try { return track.albumArtist(); }
    catch (error) { return ""; }
}
var data = !track ? {state: state} : {
    state: state,
    spotifyUrl: track.spotifyUrl(),
    name: track.name(),
    artist: track.artist(),
    album: track.album(),
    albumArtist: albumArtist(track),
    duration: track.duration(),
    trackNumber: track.trackNumber(),
    discNumber: track.discNumber(),
    artworkUrl: track.artworkUrl()
};
if (track && (data.spotifyUrl !== track.spotifyUrl() ||
              data.trackNumber !== track.trackNumber() ||
              data.name !== track.name() ||
              state !== String(spotify.playerState()))) {
    data.unstable = true;
}
if (track && !data.unstable) {
    data.position = spotify.playerPosition();
    if (data.spotifyUrl !== track.spotifyUrl()) data.unstable = true;
}
JSON.stringify(data);
'''

    @staticmethod
    def _run_jxa(script: str) -> str:
        """Run a small Spotify JXA command and return its stdout."""
        try:
            result = subprocess.run(
                ['osascript', '-l', 'JavaScript', '-e', script],
                capture_output=True,
                text=True,
                errors='replace',
                timeout=5
            )
        except (OSError, subprocess.TimeoutExpired) as exc:
            raise RuntimeError(f"Could not control the Spotify app: {exc}") from exc

        if result.returncode != 0:
            detail = result.stderr.strip() or 'unknown AppleScript error'
            raise RuntimeError(f"Could not control the Spotify app: {detail}")
        return result.stdout.strip()

    def current_user(self) -> Dict[str, str]:
        return {'display_name': 'Spotify for macOS'}

    def current_playback(self) -> Optional[Dict[str, Any]]:
        try:
            data = json.loads(self._run_jxa(self._PLAYBACK_SCRIPT))
        except (TypeError, json.JSONDecodeError) as exc:
            raise RuntimeError("Spotify returned invalid playback information") from exc

        if data.get('unstable'):
            return {'unstable': True}

        spotify_url = data.get('spotifyUrl') or ''
        if not spotify_url.startswith(('spotify:track:', 'spotify:local:')):
            return None
        track_id = spotify_url.rsplit(':', 1)[-1] if spotify_url else ''
        if not track_id or not data.get('name'):
            return None

        artwork_url = data.get('artworkUrl') or ''
        images = [{'url': artwork_url}] if artwork_url else []
        track = {
            'id': spotify_url if spotify_url.startswith('spotify:local:') else track_id,
            'name': data.get('name') or 'Unknown title',
            'artists': [{'name': data.get('artist') or 'Unknown artist'}],
            'album': {
                'name': data.get('album') or 'Unknown album',
                'artists': [
                    {'name': name.strip()} for name in (data.get('albumArtist') or '').split('|')
                    if name.strip()
                ],
                'release_date': '',
                'images': images
            },
            'duration_ms': int(data.get('duration') or 1),
            'track_number': int(data.get('trackNumber') or 0),
            'disc_number': int(data.get('discNumber') or 0)
        }
        return {
            'is_playing': data.get('state') == 'playing',
            'progress_ms': int(float(data.get('position') or 0) * 1000),
            'item': track
        }

    def pause(self) -> None:
        self._run_jxa('Application("Spotify").pause()')

    def play(self) -> None:
        self._run_jxa('Application("Spotify").play()')

    def seek(self, seconds: float) -> None:
        position = max(0.0, float(seconds))
        self._run_jxa(
            f'var spotify=Application("Spotify"); spotify.playerPosition={position:.3f};'
        )



# --- Context Managers for Resource Management ---

@contextmanager
def file_lock(lock_path: Path, timeout: float = 5.0):
    """Cross-platform file locking context manager. Degrades gracefully if locking is unavailable."""
    lock_file = None
    locked = False
    try:
        if os.name == 'nt' and HAS_WIN32:
            lock_file = open(lock_path, 'w')
            try:
                win32file.LockFileEx(
                    win32file._get_osfhandle(lock_file.fileno()),
                    win32con.LOCKFILE_EXCLUSIVE_LOCK,
                    0,
                    -0x10000,
                    pywintypes.OVERLAPPED()
                )
                locked = True
            except Exception as lock_err:
                logging.warning(f"File locking (Win32) failed: {lock_err}")
        elif os.name != 'nt':
            lock_file = open(lock_path, 'w')
            try:
                fcntl.flock(lock_file.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                locked = True
            except Exception as lock_err:
                logging.warning(f"File locking (fcntl) failed: {lock_err}")

        yield

    finally:
        if lock_file:
            try:
                if locked:
                    if os.name == 'nt' and HAS_WIN32:
                        try:
                            win32file.UnlockFileEx(
                                win32file._get_osfhandle(lock_file.fileno()),
                                0,
                                -0x10000,
                                pywintypes.OVERLAPPED()
                            )
                        except Exception:
                            pass
                    elif os.name != 'nt':
                        try:
                            fcntl.flock(lock_file.fileno(), fcntl.LOCK_UN)
                        except Exception:
                            pass
            except Exception:
                pass
            try:
                lock_file.close()
            except Exception:
                pass


# --- 1. CONFIGURATION & LOGGING ---

DEFAULT_CONFIG = {
    'Recording': {
        'device_id': '', 'ffmpeg_name': PREFERRED_INPUT_NAME, 'sample_rate': '44100', 'bit_depth': '24',
        'channels': '2', 'output_format': 'flac', 'output_directory': 'Recordings',
        'auto_start': 'false', 'overwrite_existing': 'false', 'force_safe_mode': 'false',
        'max_retries': '3', 'retry_delay': '1'
    },
    'QualityDisplay': {
        'show_sample_rate': 'true', 'show_bit_depth': 'true', 'show_channels': 'true',
        'show_lr_meters': 'true', 'show_peak_hold': 'true'
    },
    'UIOptions': {
        'show_analysis_status': 'false'
    },
    'Diagnostics': {
        'enable_logging': 'true', 'log_level': 'info', 'log_file': 'spyto_system.log',
        'ffmpeg_log_file': 'spyto_ffmpeg.log', 'max_log_size_mb': '5', 'log_analysis': 'false',
        'clear_log_on_startup': 'false'
    },
    'UI': {
        'theme': 'dark', 'show_status_strip': 'true', 'show_file_path': 'true',
        'smooth_meter_animation': 'true'
    },
    'SafetyChecks': {
        'validate_device': 'true', 'validate_output_path': 'true', 'validate_stereo': 'true',
        'validate_encoder': 'true', 'validate_file_integrity': 'true'
    },
    'Debug': {
        'show_debug_overlay': 'false', 'watchdog_enabled': 'true'
    },
    'Naming': {
        'naming_format': '{track_no}. {artist} - {title}',
        'organize_by': 'artist/album'
    },
    'Webhooks': {
        'discord_url': '',
        'notify_on_track_saved': 'true',
        'notify_on_session_end': 'true'
    },
    'SpotifyAPI': {
        'SPOTIPY_CLIENT_ID': '', 'SPOTIPY_CLIENT_SECRET': ''
    }
}


def resolve_path(path_str: Union[str, Path]) -> Path:
    """Ensures all paths are absolute and relative to the script directory.
    Returns a resolved absolute path; relative inputs are anchored to BASE_DIR.
    """
    p = Path(path_str) if not isinstance(path_str, Path) else path_str
    resolved = p if p.is_absolute() else BASE_DIR / p
    return resolved.resolve()


def load_config() -> configparser.ConfigParser:
    """Loads config.ini with validation and auto-populates missing defaults."""
    # Track names, paths and secrets may contain literal '%' characters.
    cfg = configparser.ConfigParser(interpolation=None)

    if CONFIG_FILE_PATH.exists():
        try:
            cfg.read(CONFIG_FILE_PATH, encoding='utf-8')
        except Exception as e:
            console.print(f"[yellow]Warning: Could not read config file: {e}[/yellow]")

    modified = False
    for section, keys in DEFAULT_CONFIG.items():
        if not cfg.has_section(section):
            cfg.add_section(section)
            modified = True
        for key, val in keys.items():
            if not cfg.has_option(section, key):
                cfg.set(section, key, val)
                modified = True

    if cfg.get('Recording', 'sample_rate') not in ['44100', '48000', '96000']:
        cfg.set('Recording', 'sample_rate', '44100')
        modified = True

    if cfg.get('Recording', 'bit_depth') not in ['16', '24', '32']:
        cfg.set('Recording', 'bit_depth', '24')
        modified = True

    if cfg.get('Recording', 'output_format') not in ['flac', 'm4a', 'mp3']:
        cfg.set('Recording', 'output_format', 'flac')
        modified = True

    if modified:
        try:
            with file_lock(LOCK_FILE_PATH):
                with open(CONFIG_FILE_PATH, 'w', encoding='utf-8') as f:
                    cfg.write(f)
        except Exception as e:
            console.print(f"[red]Error saving config: {e}[/red]")

    return cfg


def setup_logging(config: configparser.ConfigParser) -> None:
    """Initialises rotating logs with error handling."""
    if not config['Diagnostics'].getboolean('enable_logging'):
        logging.getLogger().addHandler(logging.NullHandler())
        return

    try:
        sys_log = resolve_path(config['Diagnostics'].get('log_file'))

        if config['Diagnostics'].getboolean('clear_log_on_startup'):
            try:
                if sys_log.exists():
                    sys_log.unlink()
            except Exception:
                pass

        sys_log.parent.mkdir(parents=True, exist_ok=True)

        handler = RotatingFileHandler(
            sys_log,
            maxBytes=int(config['Diagnostics'].get('max_log_size_mb', 5)) * 1024 * 1024,
            backupCount=2,
            encoding='utf-8'
        )
        handler.setFormatter(logging.Formatter('%(asctime)s - %(levelname)s - %(message)s'))

        logger = logging.getLogger()
        logger.setLevel(getattr(logging, config['Diagnostics'].get('log_level', 'info').upper(), logging.INFO))

        for h in logger.handlers[:]:
            logger.removeHandler(h)

        logger.addHandler(handler)

        if config['Diagnostics'].get('log_level', 'info').upper() == 'DEBUG':
            console_handler = logging.StreamHandler()
            console_handler.setFormatter(logging.Formatter('%(levelname)s: %(message)s'))
            logger.addHandler(console_handler)

        logging.info(f"SpytoRec {SCRIPT_VERSION} started on {platform.system()} {platform.release()}")

    except Exception as e:
        console.print(f"[red]Failed to setup logging: {e}[/red]")
        logging.basicConfig(level=logging.INFO)


cfg = configparser.ConfigParser(interpolation=None)
cfg.read_dict(DEFAULT_CONFIG)

# Cache frequently-accessed config values for audio callback hot path
_smooth_meter = cfg['UI'].getboolean('smooth_meter_animation')


# --- 2. HELPER FUNCTIONS & LOGIC ---

def set_state(new_state: str, msg: str = "") -> bool:
    """Thread-safe application state transitions with validation."""
    global current_state, last_error_msg, error_count

    with state_lock:
        old_state = current_state
        if new_state == old_state:
            return False

        allowed_states = VALID_STATE_TRANSITIONS.get(old_state, set())

        if new_state not in allowed_states:
            logging.warning(f"Invalid state transition: {old_state} -> {new_state}")
            return False

        logging.info(f"State: {old_state} -> {new_state} {f'[{msg}]' if msg else ''}")
        current_state = new_state

        if new_state == STATE_ERROR:
            last_error_msg = msg
            error_count += 1
        elif new_state == STATE_RECOVERING:
            error_count = max(0, error_count - 1)
        elif new_state == STATE_IDLE:
            error_count = 0

        return True


def get_state() -> str:
    """Get current application state."""
    with state_lock:
        return current_state


def handle_error_recovery(error, last_error_time, error_recovery_delay):
    """Common error recovery logic for main loop exception handlers."""
    if time.time() - last_error_time > error_recovery_delay:
        set_state(STATE_ERROR, str(error))
        time.sleep(5)
        set_state(STATE_RECOVERING)
        time.sleep(2)
        set_state(STATE_MONITORING)
        return time.time()
    else:
        time.sleep(1)
        return last_error_time


def clean_filename(name: str) -> str:
    """Strips illegal filesystem characters from filenames (cross-platform safe)."""
    if not name:
        return "unknown"
    cleaned = re.sub(r'[\\/*?:"<>|\r\n\t]', '', str(name))
    cleaned = cleaned.strip('. ')
    if len(cleaned) > 200:
        cleaned = cleaned[:200]
    return cleaned or "unknown"


def get_tail_logs(n: int = 4) -> str:
    """Safely retrieves end of log file for UI display by seeking from the end."""
    if not cfg['Diagnostics'].getboolean('enable_logging'):
        return "Logging Disabled"

    path = resolve_path(cfg['Diagnostics'].get('log_file'))
    try:
        if not path.exists():
            return "Waiting for logs..."

        with open(path, 'rb') as f:
            f.seek(0, 2)  # Seek to end
            file_size = f.tell()
            if file_size == 0:
                return "Waiting for logs..."
            # Read last 4KB — more than enough for a few log lines
            read_size = min(file_size, 4096)
            f.seek(-read_size, 2)
            data = f.read().decode('utf-8', errors='replace')
            lines = [line.strip() for line in data.split('\n') if line.strip()]
            return '\n'.join(lines[-n:])
    except Exception:
        return "Waiting for logs..."


def load_blocklist() -> List[str]:
    """Loads the blocklist.txt file into a list of rules."""
    blocklist = []
    path = resolve_path('blocklist.txt')
    if path.exists():
        try:
            with open(path, 'r', encoding='utf-8') as f:
                blocklist = [line.strip().lower() for line in f if line.strip() and not line.startswith('#')]
        except Exception as e:
            logging.error(f"Failed to load blocklist: {e}")
    return blocklist

def is_track_blocked(track: Dict, blocklist: List[str]) -> Tuple[bool, str]:
    """Checks if a track matches any blocklist rule."""
    if not blocklist:
        return False, ""
    
    track_id = track.get('id', '').lower()
    title = track.get('name', '').lower()
    artist = track.get('artists', [{}])[0].get('name', '').lower()

    for rule in blocklist:
        if rule.startswith('id:') and rule[3:].strip() == track_id:
            return True, f"Matched ID rule: {rule}"
        elif rule.startswith('artist:') and rule[7:].strip() in artist:
            return True, f"Matched Artist rule: {rule}"
        elif rule.startswith('title:') and rule[6:].strip() in title:
            return True, f"Matched Title rule: {rule}"
            
    return False, ""

def send_webhook(message: str) -> None:
    """Sends a notification to a Discord webhook if configured."""
    webhook_url = cfg['Webhooks'].get('discord_url', '').strip()
    if not webhook_url:
        return
        
    try:
        payload = {"content": message}
        requests.post(webhook_url, json=payload, timeout=5)
    except Exception as e:
        logging.error(f"Failed to send webhook: {e}")


def cleanup_resources() -> None:
    """Clean up all resources before exit."""
    global active_monitor_stream, ffmpeg_process

    logging.info("Cleaning up resources...")

    stop_monitor_stream()

    with ffmpeg_lock:
        if ffmpeg_process and ffmpeg_process.poll() is None:
            try:
                safely_stop_ffmpeg(ffmpeg_process)
            except Exception:
                pass
        ffmpeg_process = None

    stop_event.set()

    for handler in logging.getLogger().handlers:
        try:
            handler.close()
        except Exception:
            pass

    try:
        if LOCK_FILE_PATH.exists():
            LOCK_FILE_PATH.unlink()
    except Exception:
        pass


def signal_handler(signum, frame):
    """Handle system signals gracefully."""
    print(f"\nReceived signal {signum}, shutting down...")
    stop_event.set()
    sys.exit(0)


# --- 3. HARDWARE & MONITORING ---

def stop_monitor_stream() -> None:
    """Stop the shared PortAudio capture stream and finish its FFmpeg pipe."""
    global active_monitor_stream, audio_writer_queue, audio_writer_thread
    global audio_writer_error

    try:
        if active_monitor_stream:
            stream = active_monitor_stream
            active_monitor_stream = None
            try:
                stream.stop()
            except Exception as exc:
                audio_writer_error = f'Input stream could not stop: {exc}'
                logging.error(audio_writer_error)
            finally:
                try:
                    stream.close()
                except Exception as exc:
                    audio_writer_error = f'Input stream could not close: {exc}'
                    logging.error(audio_writer_error)

        if audio_writer_queue is not None:
            try:
                # Preserve queued samples while a healthy writer drains them.
                audio_writer_queue.put(None, timeout=5)
            except queue.Full:
                audio_writer_error = 'Audio writer queue did not drain during shutdown'
                logging.error(audio_writer_error)
        if audio_writer_thread is not None:
            audio_writer_thread.join(timeout=10)
            if audio_writer_thread.is_alive():
                audio_writer_error = 'Audio pipe writer did not stop in time'
                logging.error(audio_writer_error)
            else:
                audio_writer_thread = None
        audio_writer_queue = None
    except Exception as e:
        logging.error(f"Monitor stop failed: {e}")


def audio_callback_factory(idx: int):
    """Factory for simple meter callbacks."""
    def cb(indata, frames, time_info, status):
        try:
            rms = np.sqrt(np.mean(indata**2))
            with meter_lock:
                meter_data[idx] = rms
                meter_peaks[idx] = max(meter_peaks.get(idx, 0.0), rms)
        except Exception:
            pass
    return cb


def live_monitor_callback(indata, frames, time_info, status) -> None:
    """Dual-purpose callback: Powers UI meters and monitors audio levels."""
    global smoothed_rms_l, smoothed_rms_r, peak_l, peak_r, raw_l, raw_r, mono_warning_frames
    global last_heartbeat

    try:
        last_heartbeat = time.time()

        if indata.shape[1] >= 2:
            raw_l = float(np.sqrt(np.mean(indata[:, 0]**2)))
            raw_r = float(np.sqrt(np.mean(indata[:, 1]**2)))
        else:
            raw_l = raw_r = float(np.sqrt(np.mean(indata[:, 0]**2)))

        alpha = 0.4 if _smooth_meter else 1.0
        smoothed_rms_l = (alpha * raw_l) + ((1 - alpha) * smoothed_rms_l)
        smoothed_rms_r = (alpha * raw_r) + ((1 - alpha) * smoothed_rms_r)

        peak_l = max(float(np.max(np.abs(indata[:, 0]))), peak_l * 0.99)
        peak_r = max(float(np.max(np.abs(indata[:, -1]))), peak_r * 0.99)

        if raw_l > 0.01 and abs(raw_l - raw_r) < 0.0001:
            mono_warning_frames += 1
        else:
            mono_warning_frames = max(0, mono_warning_frames - 2)

    except Exception as e:
        logging.debug(f"Monitor callback error: {e}")


def recording_audio_callback(indata, frames, time_info, status) -> None:
    """Meter and enqueue one PCM block from the single capture stream."""
    global audio_queue_drops, audio_writer_error, audio_frames_queued

    if status:
        # PortAudio can lose input samples without filling our Python queue.
        audio_writer_error = f'PortAudio capture error: {status}'
    if not np.isfinite(indata).all():
        audio_writer_error = 'Audio input contains non-finite samples'
        return

    live_monitor_callback(indata, frames, time_info, status)
    try:
        if audio_writer_queue is not None:
            audio_writer_queue.put_nowait(indata.tobytes())
            audio_frames_queued += frames
    except queue.Full:
        audio_queue_drops += 1


def audio_pipe_writer(proc: subprocess.Popen, pcm_queue: queue.Queue) -> None:
    """Drain queued PCM blocks into FFmpeg without blocking CoreAudio."""
    global audio_writer_error

    try:
        while True:
            # Keep a reference to this recording's queue. A delayed writer must
            # never consume blocks belonging to the next recording.
            block = pcm_queue.get()
            if block is None:
                break
            proc.stdin.write(block)
    except (BrokenPipeError, OSError) as e:
        audio_writer_error = str(e)
        logging.error(f"Audio pipe writer failed: {e}")
    finally:
        try:
            if proc.stdin and not proc.stdin.closed:
                proc.stdin.close()
        except Exception:
            pass


def start_recording_stream(idx: int, sr: int, ch: int, proc: subprocess.Popen) -> bool:
    """Capture once with PortAudio and feed both meters and FFmpeg."""
    global active_monitor_stream, audio_writer_queue, audio_writer_thread
    global audio_writer_error, audio_queue_drops, audio_frames_queued

    if ch < 2 and cfg['SafetyChecks'].getboolean('validate_stereo'):
        logging.error("Stereo validation failed: need at least 2 channels")
        return False

    try:
        stop_monitor_stream()
        if audio_writer_thread is not None:
            raise RuntimeError('The previous audio writer is still running')
        audio_writer_error = None
        audio_queue_drops = 0
        audio_frames_queued = 0
        audio_writer_queue = queue.Queue(maxsize=512)
        audio_writer_thread = threading.Thread(
            target=audio_pipe_writer,
            args=(proc, audio_writer_queue),
            daemon=True
        )
        audio_writer_thread.start()

        active_monitor_stream = sd.InputStream(
            device=idx,
            channels=ch,
            samplerate=sr,
            dtype='float32',
            extra_settings=get_input_extra_settings(),
            callback=recording_audio_callback,
            blocksize=1024,
            latency='high'
        )
        active_monitor_stream.start()
        logging.info(f"PCM capture pipe started on device {idx} at {sr}Hz")
        return True
    except Exception as e:
        logging.error(f"PCM capture pipe failed: {e}")
        stop_monitor_stream()
        return False


def normalize_audio_device_name(name: str) -> str:
    """Normalize an audio device name for stable, case-insensitive matching."""
    return re.sub(r'\s+', ' ', str(name).strip()).casefold()


def singularize_recordings(name: str) -> str:
    """Accept the common recording/recordings spelling variation."""
    normalized = normalize_audio_device_name(name)
    if normalized.endswith(' recordings'):
        return normalized[:-1]
    return normalized


def find_input_device_by_name(devices, requested_name: str) -> Optional[Tuple[int, Dict[str, Any]]]:
    """Find an input by name without relying on PortAudio's unstable index."""
    if not requested_name:
        return None

    requested = normalize_audio_device_name(requested_name)
    inputs = [
        (idx, dict(device))
        for idx, device in enumerate(devices)
        if device['max_input_channels'] > 0
    ]

    for idx, device in inputs:
        if normalize_audio_device_name(device['name']) == requested:
            return idx, device

    requested_singular = singularize_recordings(requested_name)
    for idx, device in inputs:
        if singularize_recordings(device['name']) == requested_singular:
            return idx, device

    return None


def save_hardware_config(name: str, idx: int, sample_rate: int, channels: int) -> None:
    """Persist a resolved audio input using its current name and index."""
    cfg.set('Recording', 'ffmpeg_name', name)
    cfg.set('Recording', 'device_id', str(idx))
    cfg.set('Recording', 'sample_rate', str(sample_rate))
    cfg.set('Recording', 'channels', str(channels))

    try:
        with file_lock(LOCK_FILE_PATH):
            with open(CONFIG_FILE_PATH, 'w', encoding='utf-8') as f:
                cfg.write(f)
    except Exception as e:
        console.print(f"[yellow]Could not save config: {e}[/yellow]")


def discover_hardware(ffmpeg_path: str) -> Tuple[str, int, int, int]:
    """List every usable input and select one with normal terminal input."""
    set_state(STATE_IDLE, "Hardware Discovery")
    console.clear()

    try:
        devices = sd.query_devices()
    except Exception as e:
        console.print(f"[red]Failed to query audio devices: {e}[/red]")
        sys.exit(1)

    input_devices = []
    dshow_names = []

    # Poll FFmpeg for Friendly DShow Names (Windows only)
    if os.name == 'nt':
        try:
            p = subprocess.run(
                [ffmpeg_path, '-list_devices', 'true', '-f', 'dshow', '-i', 'dummy'],
                capture_output=True,
                text=True,
                errors='ignore',
                timeout=10
            )
            dshow_names = re.findall(r'"(.+?)"', p.stderr)
        except Exception as e:
            console.print(f"[yellow]Warning: Could not list FFmpeg devices: {e}[/yellow]")

    # Do not open every input concurrently. Virtual devices and exclusive-mode
    # drivers can reject that probe even though they work when selected alone.
    for i, d in enumerate(devices):
        if d['max_input_channels'] > 0:
            try:
                hostapi = sd.query_hostapis(d['hostapi'])
                if 'WDM-KS' not in hostapi['name']:
                    input_devices.append((i, dict(d)))
            except Exception:
                input_devices.append((i, dict(d)))

    if not input_devices:
        console.print("[red]No suitable input devices found![/red]")
        sys.exit(1)

    table = Table(title="[bold cyan]Hardware Selection[/bold cyan]")
    table.add_column("ID", justify="center")
    table.add_column("Device Name")
    table.add_column("Details", style="magenta")
    table.add_column("Default", justify="center")

    rows = {}
    preferred = find_input_device_by_name(devices, PREFERRED_INPUT_NAME)
    preferred_idx = preferred[0] if preferred else None
    default_row = None

    for row, (idx, device) in enumerate(input_devices, start=1):
        is_preferred = idx == preferred_idx
        if is_preferred:
            default_row = row
        rows[row] = {**device, 'idx': idx}
        table.add_row(
            str(row),
            Text(str(device['name'])),
            f"{int(device['default_samplerate'])}Hz | {device['max_input_channels']}ch",
            "recommended" if is_preferred else ""
        )

    console.print(Panel(table))
    prompt = "Select input number"
    if default_row is not None:
        prompt += f" [{default_row}]"

    selected = None
    while selected is None:
        try:
            raw_choice = console.input(f"[bold yellow]{prompt}:[/bold yellow] ").strip()
        except EOFError:
            if default_row is None:
                raise RuntimeError('No interactive terminal: configure an input device in config.ini')
            raw_choice = ""

        if not raw_choice and default_row is not None:
            raw_choice = str(default_row)

        if raw_choice.isdigit() and int(raw_choice) in rows:
            selected = rows[int(raw_choice)]
        else:
            console.print("[red]Enter one of the input numbers shown above.[/red]")

    # Find best FFmpeg name match (Windows DShow only)
    best_name = selected['name']
    if os.name == 'nt':
        for dshow_name in dshow_names:
            if selected['name'][:15] in dshow_name:
                best_name = dshow_name
                break

    save_hardware_config(
        best_name,
        selected['idx'],
        int(selected['default_samplerate']),
        selected['max_input_channels']
    )

    return best_name, selected['idx'], int(selected['default_samplerate']), selected['max_input_channels']


# --- 4. RECORDING & SUBPROCESS ---

def watchdog_worker() -> None:
    """Monitors health of recording threads and FFmpeg."""
    last_sz = 0
    last_file_ref = None
    last_growth_time = time.monotonic()
    no_heartbeat_count = 0

    while not stop_event.is_set():
        try:
            time.sleep(2.0)

            if not cfg['Debug'].getboolean('watchdog_enabled'):
                continue

            current_state_val = get_state()

            if current_state_val == STATE_RECORDING:
                if audio_queue_drops:
                    logging.error(f"Audio capture queue dropped {audio_queue_drops} block(s)")
                    set_state(STATE_ERROR, "Audio capture dropped samples")
                if audio_writer_error:
                    set_state(STATE_ERROR, "Audio pipe failed")

            # The macOS PCM capture stream also drives the meters, so its
            # callback heartbeat independently verifies that CoreAudio is live.
            if current_state_val == STATE_RECORDING and active_monitor_stream is not None:
                if time.time() - last_heartbeat > HEARTBEAT_TIMEOUT:
                    no_heartbeat_count += 1
                    if no_heartbeat_count >= 3:
                        logging.error("Audio stream heartbeat lost")
                        set_state(STATE_ERROR, "Audio stream lost")
                else:
                    no_heartbeat_count = 0

            # Check FFmpeg process
            with ffmpeg_lock:
                if ffmpeg_process and ffmpeg_process.poll() is not None:
                    returncode = ffmpeg_process.poll()
                    logging.error(f"FFmpeg terminated with code {returncode}")
                    set_state(STATE_ERROR, f"FFmpeg terminated (code {returncode})")

            # Check file growth
            if current_state_val == STATE_RECORDING and watchdog_file_ref and watchdog_file_ref.exists():
                try:
                    if watchdog_file_ref != last_file_ref:
                        last_file_ref = watchdog_file_ref
                        last_sz = -1
                        last_growth_time = time.monotonic()

                    sz = watchdog_file_ref.stat().st_size
                    if sz != last_sz:
                        last_sz = sz
                        last_growth_time = time.monotonic()
                    elif sz > 0 and time.monotonic() - last_growth_time >= FILE_STALL_TIMEOUT:
                        logging.error(
                            f"Recording file stalled for {int(FILE_STALL_TIMEOUT)}+ seconds, "
                            "triggering recovery"
                        )
                        set_state(STATE_ERROR, "Recording stalled")
                except Exception as e:
                    logging.debug(f"File size check failed: {e}")
            else:
                last_file_ref = None
                last_sz = 0
                last_growth_time = time.monotonic()

        except Exception as e:
            logging.error(f"Watchdog error: {e}")


def get_final_path(out_dir: Path, track_info: Dict, naming_format: str, output_format: str = 'flac') -> Tuple[Path, Path]:
    """Generates the target directory and final path for a track based on config rules.
    Returns (target_dir, final_path).
    """
    artist = clean_filename(track_info['artists'][0]['name'])
    album = clean_filename(track_info['album']['name'])
    title = clean_filename(track_info['name'])
    track_no = str(track_info.get('track_number', 0)).zfill(2)
    year = (track_info['album'].get('release_date') or '')[:4]

    tags = {
        'artist': artist,
        'album': album,
        'title': title,
        'track_no': track_no,
        'year': year
    }

    organize_by = cfg['Naming'].get('organize_by', 'none').lower()
    if organize_by == 'artist/album':
        target_dir = out_dir / artist / album
    elif organize_by == 'artist':
        target_dir = out_dir / artist
    else:
        target_dir = out_dir

    try:
        final_name = naming_format.format(**tags)
    except (KeyError, ValueError, IndexError) as e:
        logging.warning(f"Missing tag in naming format: {e}, using fallback")
        final_name = f"{track_no}. {artist} - {title}"

    final_name = clean_filename(final_name)
    final_path = target_dir / f"{final_name}.{output_format}"
    
    return target_dir, final_path


def track_identity(track: Dict) -> tuple:
    """Fields that must agree before a playback transition can be acted on."""
    return (
        track['id'], track['name'], track['album']['name'],
        track.get('disc_number'), track.get('track_number'), track.get('duration_ms'),
        tuple(artist['name'] for artist in track['artists'])
    )


def is_playing_track(playback) -> bool:
    return bool(
        playback and playback.get('is_playing') and playback.get('item')
        and playback['item'].get('type', 'track') == 'track'
    )


def confirm_local_transition(sp, playback):
    """Confirm a new track before pausing or seeking on Spotify for macOS."""
    time.sleep(0.15)
    confirmed = spotify_with_retry(sp)
    if not is_playing_track(confirmed) or track_identity(confirmed['item']) != track_identity(playback['item']):
        logging.info('Waiting for Spotify track metadata to settle')
        return None
    return confirmed


def write_flac_tags(audio, track_info: Dict) -> None:
    audio['title'] = track_info['name']
    audio['artist'] = [artist['name'] for artist in track_info['artists']]
    audio['album'] = track_info['album']['name']
    album_artists = [artist['name'] for artist in track_info['album'].get('artists', [])]
    if album_artists:
        audio['albumartist'] = album_artists
    if track_info.get('track_number'):
        audio['tracknumber'] = str(track_info['track_number']).zfill(2)
    if track_info.get('disc_number'):
        audio['discnumber'] = str(track_info['disc_number'])
    date = track_info['album'].get('release_date')
    if date:
        audio['date'] = date


class CaptureTrackClock:
    """Relate Spotify's track position to the PCM frame counter."""

    def __init__(self, sample_rate: int):
        self.sample_rate = sample_rate
        self.offsets = deque(maxlen=7)
        self.continuous = True

    def observe(self, progress_ms: int, frames: int) -> None:
        if progress_ms <= 0 or not self.continuous:
            return
        offset = frames - round(progress_ms * self.sample_rate / 1000)
        if not self.offsets and abs(offset) > 5 * self.sample_rate:
            self.continuous = False
        elif len(self.offsets) >= 2 and abs(offset - np.median(self.offsets)) > self.sample_rate * 0.35:
            # A seek or playback stall breaks the duration-to-PCM mapping.
            self.continuous = False
        else:
            self.offsets.append(offset)

    def end_sample(self, duration_ms: int, output_rate: int) -> Optional[int]:
        if not self.continuous or not self.offsets or duration_ms <= 0:
            return None
        start = np.median(self.offsets) / self.sample_rate
        return round((start + duration_ms / 1000) * output_rate)


def decode_flac_slice(path: Path, start: int, end: int, channels: int, ffmpeg_path: str) -> np.ndarray:
    """Decode by sample range, including FLAC files without a seek table."""
    data = subprocess.run(
        [ffmpeg_path, '-nostdin', '-v', 'error', '-xerror', '-i', str(path),
         '-map', '0:a:0', '-af', f'atrim=start_sample={start}:end_sample={end}',
         '-f', 's32le', 'pipe:1'],
        check=True, capture_output=True, timeout=60,
    ).stdout
    return np.frombuffer(data, dtype='<i4').reshape(-1, channels)


def find_flac_end(path: Path, info, estimate: int, ffmpeg_path: str) -> int:
    """Prefer a nearby digital-silence interval over a clock-only cut."""
    rate = info.sample_rate
    total = info.total_samples
    if estimate >= total:
        return total
    if estimate <= 0:
        raise ValueError('Invalid FLAC track boundary')
    start = max(0, estimate - rate)
    end = min(total, estimate + rate)
    pcm = decode_flac_slice(path, start, end, info.channels, ffmpeg_path)
    silent = np.all(pcm == 0, axis=1)
    edges = np.flatnonzero(np.diff(np.r_[False, silent, False]))
    candidates = []
    for left, right in zip(edges[::2], edges[1::2]):
        if right - left < rate * 0.1:
            continue
        cut = min(max(estimate, start + int(left)), start + int(right) - 1)
        if abs(cut - estimate) <= rate * 0.35:
            candidates.append(cut)
    return min(candidates, key=lambda cut: abs(cut - estimate), default=estimate)


def write_flac_prefix(source: Path, target: Path, end_sample: int, ffmpeg_path: str = 'ffmpeg') -> None:
    """Copy the selected PCM samples losslessly, including all tags and artwork."""
    original = FLAC(source)
    info = original.info
    if not 0 < end_sample <= info.total_samples:
        raise ValueError('FLAC end sample is outside the source')
    subprocess.run(
        [ffmpeg_path, '-nostdin', '-v', 'error', '-xerror', '-n', '-i', str(source),
         '-map', '0:a:0', '-af', f'atrim=end_sample={end_sample}',
         '-c:a', 'flac', '-sample_fmt', 's16' if info.bits_per_sample <= 16 else 's32',
         '-bits_per_raw_sample', str(info.bits_per_sample), '-compression_level', '8', str(target)],
        check=True, capture_output=True, timeout=120,
    )
    trimmed = FLAC(target)
    result = trimmed.info
    if (result.total_samples, result.sample_rate, result.channels, result.bits_per_sample) != (
        end_sample, info.sample_rate, info.channels, info.bits_per_sample
    ):
        raise RuntimeError('Trimmed FLAC has an unexpected PCM format or length')
    trimmed.clear()
    if original.tags:
        trimmed.update(original.tags)
    for picture in original.pictures:
        trimmed.add_picture(picture)
    trimmed.save()


def finalize(
    temp_file: Path,
    out_dir: Path,
    track_info: Dict,
    naming_format: str,
    output_format: str = 'flac',
    ffmpeg_path: str = 'ffmpeg',
    flac_end_sample: Optional[int] = None,
) -> Dict:
    """Tags and moves the recorded file with integrity checking.
    Returns a dict with 'ok': bool, 'size_mb': float, 'path': str on success,
    or {'ok': False} on failure.
    """
    if not temp_file or not temp_file.exists():
        return {'ok': False}

    try:
        if audio_queue_drops or audio_writer_error:
            raise RuntimeError(
                f'Incomplete capture: {audio_queue_drops} dropped blocks; {audio_writer_error or ""}'
            )

        # A short or silent FLAC can legitimately occupy less than 8 KB.
        # Inspect the stream instead of deleting it based on compressed size.
        reader = {'flac': FLAC, 'm4a': MP4, 'mp3': MP3}[output_format]
        recorded_audio = reader(temp_file)
        measured_duration = float(recorded_audio.info.length)
        if cfg['SafetyChecks'].getboolean('validate_file_integrity') and measured_duration <= 0:
            raise RuntimeError('Recorded stream has no audio samples')

        # A polling loop can notice a repeat or track change a fraction of a
        # second late. Cap M4A audio at Spotify's authoritative duration so the
        # next intro (or the start of a repeated track) is never appended.
        expected_duration = float(track_info.get('duration_ms') or 0) / 1000.0
        if output_format == 'flac' and flac_end_sample is not None:
            info = recorded_audio.info
            cut = find_flac_end(temp_file, info, flac_end_sample, ffmpeg_path)
            if cut < info.total_samples:
                trimmed_file = temp_file.with_name(f'{temp_file.stem}.boundary.flac')
                try:
                    write_flac_prefix(temp_file, trimmed_file, cut, ffmpeg_path)
                    trimmed_file.replace(temp_file)
                finally:
                    trimmed_file.unlink(missing_ok=True)
                removed = (info.total_samples - cut) / info.sample_rate
                measured_duration = cut / info.sample_rate
                logging.info(f'Removed {removed:.3f}s after FLAC track boundary')

        if output_format == 'm4a' and expected_duration > 0:
            if measured_duration > expected_duration + 0.10:
                trimmed_file = temp_file.with_name(
                    f"{temp_file.stem}.duration-capped{temp_file.suffix}"
                )
                try:
                    trim_result = subprocess.run(
                        [
                            ffmpeg_path, '-y', '-hide_banner', '-loglevel', 'error',
                            '-i', str(temp_file), '-map', '0:a:0',
                            '-t', f"{expected_duration:.3f}", '-c:a', 'copy',
                            '-movflags', '+faststart', str(trimmed_file)
                        ],
                        capture_output=True,
                        text=True,
                        errors='replace',
                        timeout=30
                    )
                    if trim_result.returncode != 0 or not trimmed_file.exists():
                        detail = trim_result.stderr.strip() or 'unknown FFmpeg error'
                        raise RuntimeError(f"Could not cap recording duration: {detail}")
                    trimmed_file.replace(temp_file)
                    logging.info(
                        f"Trimmed late track boundary from {measured_duration:.3f}s "
                        f"to {expected_duration:.3f}s"
                    )
                finally:
                    if trimmed_file.exists():
                        trimmed_file.unlink()

        target_dir, final_path = get_final_path(out_dir, track_info, naming_format, output_format)
        if expected_duration > 0 and measured_duration < expected_duration - 2.0:
            # Pausing or quitting mid-song must not create a full-track duplicate
            # that prevents the next complete recording from being made.
            final_path = final_path.with_name(f'{final_path.stem}.partial{final_path.suffix}')
            logging.warning(f'Keeping partial recording ({measured_duration:.2f}s): {final_path.name}')
        target_dir.mkdir(parents=True, exist_ok=True)
        date = track_info['album'].get('release_date') or ''
        track_no = str(track_info.get('track_number', 0)).zfill(2)
        disc_no = int(track_info.get('disc_number') or 0)
        artists = [artist['name'] for artist in track_info['artists']]
        album_artists = [artist['name'] for artist in track_info['album'].get('artists', [])]

        # Handle existing files
        if final_path.exists():
            if not cfg['Recording'].getboolean('overwrite_existing'):
                final_path = target_dir / f"{final_path.stem}_{uuid.uuid4().hex[:12]}.{output_format}"
                logging.info(f"File exists, created: {final_path.name}")
            else:
                logging.info(f"Overwriting existing file: {final_path.name}")

        if output_format == 'mp3':
            audio = MP3(temp_file, ID3=ID3)
            if audio.tags is None:
                audio.add_tags()
            audio.tags.add(TIT2(encoding=3, text=track_info['name']))
            audio.tags.add(TPE1(encoding=3, text=artists))
            if album_artists:
                audio.tags.add(TPE2(encoding=3, text=album_artists))
            audio.tags.add(TALB(encoding=3, text=track_info['album']['name']))
            if date:
                audio.tags.add(TYER(encoding=3, text=date[:4]))
            audio.tags.add(TRCK(encoding=3, text=track_no))
            if disc_no:
                audio.tags.add(TPOS(encoding=3, text=str(disc_no)))
        elif output_format == 'm4a':
            audio = MP4(temp_file)
            if audio.tags is None:
                audio.add_tags()
            audio['\xa9nam'] = [track_info['name']]
            audio['\xa9ART'] = artists
            if album_artists:
                audio['aART'] = album_artists
            audio['\xa9alb'] = [track_info['album']['name']]
            if date:
                audio['\xa9day'] = [date]
            audio['trkn'] = [(int(track_info.get('track_number', 0)), 0)]
            if disc_no:
                audio['disk'] = [(disc_no, 0)]
        else:
            # Load and tag the FLAC file
            audio = FLAC(temp_file)
            write_flac_tags(audio, track_info)

        # Add album art with content-type and size validation
        if not cfg['Recording'].getboolean('force_safe_mode'):
            try:
                images = track_info['album'].get('images', [])
                if images:
                    img_url = images[0]['url']
                    response = requests.get(img_url, timeout=3, stream=True)
                    if response.status_code == 200:
                        content_type = response.headers.get('Content-Type', '')
                        # Reject immediately if Content-Length header exceeds our cap
                        content_length = response.headers.get('Content-Length')
                        if content_length and int(content_length) > MAX_COVER_ART_BYTES:
                            logging.warning(f"Album art Content-Length exceeds {MAX_COVER_ART_BYTES} byte limit, skipping")
                        elif content_type.startswith('image/'):
                            # Read with size cap to prevent memory exhaustion
                            chunks = []
                            total_size = 0
                            for chunk in response.iter_content(chunk_size=65536):
                                chunks.append(chunk)
                                total_size += len(chunk)
                                if total_size > MAX_COVER_ART_BYTES:
                                    logging.warning(f"Album art exceeds {MAX_COVER_ART_BYTES} byte limit, skipping")
                                    chunks = []
                                    break
                            img_data = b''.join(chunks)
                            if img_data:
                                mime = content_type.split(';')[0].strip()
                                if output_format == 'mp3':
                                    audio.tags.add(
                                        APIC(
                                            encoding=3,
                                            mime=mime,
                                            type=3,
                                            desc='Cover',
                                            data=img_data
                                        )
                                    )
                                elif output_format == 'm4a':
                                    image_format = (
                                        MP4Cover.FORMAT_PNG
                                        if mime == 'image/png'
                                        else MP4Cover.FORMAT_JPEG
                                    )
                                    audio['covr'] = [MP4Cover(img_data, imageformat=image_format)]
                                else:
                                    picture = Picture()
                                    picture.data = img_data
                                    picture.type = 3
                                    picture.mime = mime
                                    picture.desc = "Cover Art"
                                    audio.add_picture(picture)
                                logging.debug("Added album art")
                        else:
                            logging.warning(f"Unexpected content type for album art: {content_type}")
            except Exception as e:
                logging.debug(f"Could not add album art: {e}")

        # Save the tagged file
        audio.save()

        # Move to final location
        temp_file.replace(final_path)
        size_mb = round(final_path.stat().st_size / (1024 ** 2), 2)
        logging.info(f"Finalised: {final_path.name}")
        return {'ok': True, 'size_mb': size_mb, 'path': str(final_path.name)}

    except Exception as e:
        logging.exception(f"Finalise Error: {e}")
        logging.error(f'Recording kept for recovery: {temp_file}')
        return {'ok': False}


def safely_stop_ffmpeg(proc) -> None:
    """Shutdown protocol for FFmpeg. Uses SIGTERM which FFmpeg handles gracefully."""
    if not proc or proc.poll() is not None:
        return

    try:
        # Pipe-based capture closes stdin after draining all queued PCM. Give
        # FFmpeg a chance to flush and finalise naturally before signalling it.
        if proc.stdin is not None and proc.stdin.closed:
            try:
                proc.wait(timeout=10)
                logging.info("FFmpeg finished after PCM pipe EOF")
                return
            except subprocess.TimeoutExpired:
                pass

        # SIGTERM on Unix / TerminateProcess on Windows — FFmpeg handles
        # SIGTERM gracefully by flushing buffers and finalising the output file.
        proc.terminate()

        try:
            proc.wait(timeout=10)
            logging.info("FFmpeg stopped gracefully")
        except subprocess.TimeoutExpired:
            logging.warning("FFmpeg didn't respond to SIGTERM, killing...")
            proc.kill()
            proc.wait()
            logging.warning("FFmpeg killed")

    except Exception as e:
        logging.error(f"Error stopping FFmpeg: {e}")
        try:
            proc.kill()
        except Exception:
            pass


def spotify_with_retry(sp, max_retries=3):
    """Get Spotify playback with retry logic."""
    for attempt in range(max_retries):
        try:
            return sp.current_playback()
        except SpotifyException as e:
            if e.http_status == 429:
                retry_after = int(e.headers.get('Retry-After', 5))
                logging.warning(f"Rate limited, waiting {retry_after}s")
                time.sleep(retry_after)
            elif attempt < max_retries - 1:
                logging.warning(f"Spotify API error: {e}, retrying...")
                time.sleep(1 * (attempt + 1))
            else:
                raise
        except Exception as e:
            if attempt < max_retries - 1:
                logging.warning(f"Spotify playback query failed: {e}; retrying...")
                time.sleep(1)
            else:
                raise
    raise RuntimeError('Spotify did not return playback state after repeated rate limits')


# --- 5. UI HELPER FUNCTIONS ---

def get_health_indicator(rms: float) -> str:
    """Returns health status based on the input's held sample peak."""
    if rms >= 1.0:
        return "[bold red]\U0001f534 Clipping[/bold red]"
    if rms < 0.001:
        return "[yellow]\U0001f7e1 Low[/yellow]"
    return "[green]\U0001f7e2 Good[/green]"


def build_gradient_bar(rms: float, peak: float, width: int = 40, show_peak: bool = True) -> str:
    """Builds a gradient level meter bar."""
    if np.isnan(rms) or rms <= 1e-6:
        return "[dim]\u2501[/dim]" * width

    db = 20 * np.log10(rms + 1e-9)
    db_peak = 20 * np.log10(peak + 1e-9)

    fill = int(np.clip((db + 60) / 60 * width, 0, width))
    peak_pos = int(np.clip((db_peak + 60) / 60 * width, 0, width - 1))

    bar_chars = []
    for i in range(width):
        if show_peak and i == peak_pos:
            bar_chars.append("[white]\u275a[/white]")
        elif i < fill:
            if i < width * 0.6:
                bar_chars.append("[green]\u2588[/green]")
            elif i < width * 0.85:
                bar_chars.append("[yellow]\u2588[/yellow]")
            else:
                bar_chars.append("[red]\u2588[/red]")
        else:
            bar_chars.append("[dim]\u2501[/dim]")

    return "".join(bar_chars)


def get_format_description(output_format: str, bit_depth: str, sample_rate: int) -> str:
    """Return an accurate user-facing description of the encoded output."""
    if output_format == 'm4a':
        return f"M4A AAC-LC 320kbps / {M4A_SAMPLE_RATE}Hz"
    if output_format == 'mp3':
        return f"MP3 320kbps / {sample_rate}Hz"
    return f"FLAC {bit_depth}-bit / {FLAC_SAMPLE_RATE}Hz"


def get_encoding_args(output_format: str, bit_depth: str = '24', aac_encoder=None) -> List[str]:
    """Keep the advertised format and actual FFmpeg output in sync."""
    if output_format == 'flac':
        return [
            '-ar', str(FLAC_SAMPLE_RATE),
            '-sample_fmt', 's16' if bit_depth == '16' else 's32',
            '-c:a', 'flac', '-bits_per_raw_sample', bit_depth,
            '-compression_level', '8', '-flush_packets', '1'
        ]
    if output_format == 'mp3':
        return ['-c:a', 'libmp3lame', '-b:a', '320k']
    if output_format != 'm4a' or not aac_encoder:
        raise ValueError('M4A output requires a selected AAC encoder')

    args = [
        '-af', (
            'silenceremove=start_periods=1:start_duration=0.02:'
            'start_threshold=-90dB,'
            f'volume={M4A_HEADROOM_DB}dB,aresample={M4A_SAMPLE_RATE}'
        ),
        '-c:a', aac_encoder, '-b:a', M4A_BITRATE
    ]
    if aac_encoder == 'aac_at':
        args.extend(['-aac_at_mode', 'cbr', '-aac_at_quality', '0'])
    else:
        args.extend(['-profile:a', 'aac_low', '-aac_coder', 'twoloop'])
    return args + ['-movflags', '+faststart']


def get_capture_settings(idx: int, native_rate: int, max_channels: int) -> Tuple[int, int]:
    """Prefer source-rate stereo; keep input and raw-pipe declarations identical."""
    channels = min(2, max_channels)
    if channels < 1:
        raise RuntimeError('The selected device has no input channels')
    if channels < 2 and cfg['SafetyChecks'].getboolean('validate_stereo'):
        raise RuntimeError('Select a stereo input; the selected device is mono')

    rates = list(dict.fromkeys([FLAC_SAMPLE_RATE, native_rate]))
    last_error = None
    for rate in rates:
        try:
            sd.check_input_settings(
                device=idx, channels=channels, dtype='float32', samplerate=rate,
                extra_settings=get_input_extra_settings()
            )
            if rate != FLAC_SAMPLE_RATE:
                logging.warning(
                    f'Input requires {rate}Hz; FLAC output will be resampled to {FLAC_SAMPLE_RATE}Hz'
                )
            return rate, channels
        except sd.PortAudioError as exc:
            last_error = exc
    raise RuntimeError(f'Cannot open the selected audio input: {last_error}')


def get_input_extra_settings():
    """Ask CoreAudio for the requested native rate instead of hidden conversion."""
    if sys.platform == 'darwin':
        return sd.CoreAudioSettings(
            change_device_parameters=True, fail_if_conversion_required=True,
            conversion_quality='max'
        )
    return None


# --- 6. MAIN ENGINE ---

def main():
    global ffmpeg_process, watchdog_proc_ref, watchdog_file_ref, current_track_id_ref
    global cfg, _smooth_meter, audio_writer_error

    # Parse arguments
    parser = argparse.ArgumentParser(description=f'SpytoRec v{SCRIPT_VERSION} - Spotify Recording Tool')
    parser.add_argument('--ffmpeg', default='ffmpeg', help='Path to ffmpeg executable')
    parser.add_argument('--album', help='Record only this album and exit on its end or after 30 seconds idle')
    parser.add_argument(
        '--format',
        dest='output_format',
        choices=['m4a', 'mp3', 'flac'],
        help='Output format (default: value in config.ini, initially flac)'
    )
    args = parser.parse_args()

    cfg = load_config()
    setup_logging(cfg)
    _smooth_meter = cfg['UI'].getboolean('smooth_meter_animation')

    # Load blocklist
    blocklist = load_blocklist()
    if blocklist:
        console.print(f"[green]Loaded {len(blocklist)} blocklist rules.[/green]")

    # Setup directories
    out_dir = resolve_path(cfg['Recording'].get('output_directory', 'Recordings'))
    if args.album:
        out_dir /= clean_filename(args.album)
        # A compilation can have a different artist on every track.
        cfg['Naming']['organize_by'] = 'none'
    naming_format = cfg['Naming'].get('naming_format', '{track_no}. {artist} - {title}')
    output_format = (args.output_format or cfg['Recording'].get('output_format', 'flac')).lower()
    if output_format not in ['m4a', 'mp3', 'flac']:
        output_format = 'flac'

    # Validate output directory
    try:
        out_dir.mkdir(parents=True, exist_ok=True)
        test_file = out_dir / ".perms_check"
        test_file.touch()
        test_file.unlink()
        logging.info(f"Output directory ready: {out_dir}")
    except Exception as e:
        console.print(f"[bold red]Output Path Unwritable: {e}[/bold red]")
        time.sleep(5)
        sys.exit(1)

    # Hardware initialisation. PortAudio indices can change after a reboot or
    # after connecting another interface, so resolve the configured name first.
    hw_ready = False
    saved_name = (
        cfg.get('Recording', 'ffmpeg_name', fallback='').strip()
        or PREFERRED_INPUT_NAME
    )
    try:
        devices = sd.query_devices()
        named_device = find_input_device_by_name(devices, saved_name)

        if named_device is not None:
            resolved_idx, resolved_device = named_device
            resolved_name = str(resolved_device['name'])
            resolved_sr = int(resolved_device['default_samplerate'])
            resolved_ch = int(resolved_device['max_input_channels'])
            hw_ready = True

            # DShow's capture name is not always identical to PortAudio's name.
            # Preserve it on Windows; other platforms can safely store the
            # exact currently detected name and repaired index.
            if os.name != 'nt':
                save_hardware_config(
                    resolved_name, resolved_idx, resolved_sr, resolved_ch
                )
        elif os.name == 'nt':
            # Compatibility with old Windows configs that only stored a DShow
            # friendly name and a PortAudio index.
            saved_idx = int(cfg['Recording'].get('device_id'))
            if 0 <= saved_idx < len(devices) and devices[saved_idx]['max_input_channels'] > 0:
                hw_ready = True

        if not hw_ready:
            console.print(
                f"[yellow]Audio input '{saved_name or PREFERRED_INPUT_NAME}' "
                "was not found. Select an input below.[/yellow]"
            )
    except Exception as e:
        logging.warning(f"Could not resolve saved audio device: {e}")
        console.print("[yellow]Could not validate saved device. Re-scanning...[/yellow]")

    if hw_ready:
        console.print("[yellow]Found existing config. Press SPACE in 5s to re-scan hardware...[/yellow]")
        start_time = time.time()
        rescan = False
        
        if sys.stdin.isatty():
            kb = KBHit()
            kb.set_cbreak()
            try:
                while time.time() - start_time < 5:
                    if kb.kbhit():
                        if kb.getch() == ' ':
                            rescan = True
                            break
                    time.sleep(0.1)
            finally:
                kb.set_normal_term()

        if rescan:
            hw_name, hw_idx, hw_sr, hw_ch = discover_hardware(args.ffmpeg)
        elif named_device is not None:
            hw_name = saved_name if os.name == 'nt' else resolved_name
            hw_idx = resolved_idx
            hw_sr = resolved_sr
            hw_ch = resolved_ch
        else:
            hw_name = cfg['Recording'].get('ffmpeg_name')
            hw_idx = int(cfg['Recording'].get('device_id'))
            hw_sr = int(cfg['Recording'].get('sample_rate'))
            hw_ch = int(cfg['Recording'].get('channels'))
    else:
        hw_name, hw_idx, hw_sr, hw_ch = discover_hardware(args.ffmpeg)

    try:
        if sys.platform == 'darwin':
            hw_sr, hw_ch = get_capture_settings(hw_idx, hw_sr, hw_ch)
        else:
            hw_ch = min(2, hw_ch)
        if sys.platform == 'darwin':
            ffmpeg_device_arg = 'pipe:0'
            logging.info(
                f"Audio input resolved: {hw_name} (PortAudio device {hw_idx}) "
                "-> FFmpeg PCM pipe"
            )
        else:
            ffmpeg_device_arg = get_ffmpeg_device_arg(hw_name, args.ffmpeg)
            logging.info(f"FFmpeg input resolved: {hw_name} -> {ffmpeg_device_arg}")
        set_state(STATE_IDLE, "Hardware Ready")
    except RuntimeError as e:
        console.print(f"[bold red]Audio Device Error: {e}[/bold red]")
        time.sleep(3)
        sys.exit(1)

    aac_encoder = None
    required_encoder = {'flac': 'flac', 'mp3': 'libmp3lame'}.get(output_format)
    if required_encoder and not ffmpeg_has_encoder(args.ffmpeg, required_encoder):
        raise RuntimeError(f'FFmpeg does not provide the required encoder: {required_encoder}')
    if output_format == 'm4a':
        try:
            aac_encoder = select_aac_encoder(args.ffmpeg)
            logging.info(
                f"M4A encoder selected: {aac_encoder} "
                f"(AAC-LC 320kbps/{M4A_SAMPLE_RATE}Hz)"
            )
        except RuntimeError as e:
            console.print(f"[bold red]Encoder Error: {e}[/bold red]")
            time.sleep(3)
            sys.exit(1)

    # Spotify initialisation
    client_id = cfg['SpotifyAPI'].get('SPOTIPY_CLIENT_ID', '').strip()
    client_secret = cfg['SpotifyAPI'].get('SPOTIPY_CLIENT_SECRET', '').strip()

    if client_id and client_secret:
        try:
            sp = Spotify(auth_manager=SpotifyOAuth(
                client_id=client_id,
                client_secret=client_secret,
                redirect_uri=SPOTIPY_REDIRECT_URI,
                scope=SPOTIPY_SCOPE,
                open_browser=True
            ))
            # Test auth
            sp.current_user()
            console.print("[green]Spotify API authentication successful![/green]")
        except Exception as e:
            console.print(f"[red]Failed to authenticate with Spotify: {e}[/red]")
            time.sleep(5)
            sys.exit(1)
    elif sys.platform == 'darwin':
        try:
            sp = MacOSSpotifyClient()
            sp.current_playback()
            console.print("[green]Connected to the local Spotify app.[/green]")
        except Exception as e:
            console.print(f"[red]Failed to connect to the Spotify app: {e}[/red]")
            console.print("Open Spotify and allow Terminal/Codex to control it if macOS asks.")
            time.sleep(5)
            sys.exit(1)
    else:
        console.print("[red]Spotify Credentials Missing from config.ini![/red]")
        console.print("Please add your Spotify API credentials to config.ini under [SpotifyAPI].")
        time.sleep(5)
        sys.exit(1)

    # Start background watchdog worker
    watchdog_thread = threading.Thread(target=watchdog_worker, daemon=True)
    watchdog_thread.start()

    # Setup FFmpeg logging
    ff_log_ptr = subprocess.DEVNULL
    ff_log_file = None

    if cfg['Diagnostics'].getboolean('enable_logging'):
        ff_log_file = resolve_path(cfg['Diagnostics'].get('ffmpeg_log_file', 'spyto_ffmpeg.log'))
        try:
            ff_log_ptr = open(ff_log_file, "a", encoding='utf-8')
        except Exception as e:
            logging.warning(f"Could not open FFmpeg log file: {e}")
            ff_log_ptr = subprocess.DEVNULL

    # Main loop variables
    current_track = None
    current_id = None
    is_local_playback = isinstance(sp, MacOSSpotifyClient)
    capture_clock = None
    last_progress_ms = 0
    album_last_playing = None
    temp_file = None
    last_error_time = 0
    error_recovery_delay = 2
    last_file_size_check = 0
    cached_file_size = 0.0

    # Session tracking
    session_start_time = time.time()
    session_tracks_ok = 0
    session_total_bytes = 0
    track_history = deque(maxlen=8)  # Last N tracks with status

    # Initialize recording params from config to prevent NameError on first iteration
    sr = hw_sr
    ch = hw_ch
    bit_depth = cfg['Recording'].get('bit_depth', '24')

    # Determine platform-specific FFmpeg input format
    ffmpeg_input_fmt = get_ffmpeg_input_format()

    # Initialize keyboard listener for the main loop
    kb = KBHit()
    kb.set_cbreak()

    def finish_current_capture():
        if not temp_file or not current_track:
            return {'ok': False}
        end_sample = (
            capture_clock.end_sample(current_track['duration_ms'], FLAC_SAMPLE_RATE)
            if capture_clock else None
        )
        return finalize(
            temp_file, out_dir, current_track, naming_format, output_format,
            args.ffmpeg, flac_end_sample=end_sample
        )

    set_state(STATE_MONITORING)

    try:
        with Live(Panel(Text("Waiting for Spotify...", style="yellow")), refresh_per_second=10) as live:
            while not stop_event.is_set():
                try:
                    # Get playback info with retry
                    playback = spotify_with_retry(sp)
                    playback_frames = audio_frames_queued

                    if ffmpeg_process and (
                        audio_queue_drops or audio_writer_error
                        or ffmpeg_process.poll() is not None
                        or get_state() == STATE_ERROR
                    ):
                        audio_writer_error = audio_writer_error or 'Recording process or capture failed'
                        console.print(
                            '[red]Capture failed. Stopping; the temporary recording is kept for recovery.[/red]'
                        )
                        stop_event.set()
                        break

                    if playback and playback.get('unstable'):
                        time.sleep(0.15)
                        continue

                    playing_track = is_playing_track(playback)
                    if is_local_playback and playing_track:
                        candidate = playback['item']
                        if current_track and candidate['id'] == current_id and track_identity(candidate) != track_identity(current_track):
                            # Spotify briefly reuses an ID with fields from its
                            # neighbor. Never use that sample to detect a wrap.
                            time.sleep(0.15)
                            continue
                        position = playback.get('progress_ms', 0)
                        if candidate['id'] != current_id or position + 2000 < last_progress_ms:
                            playback = confirm_local_transition(sp, playback)
                            if playback is None:
                                continue
                    if args.album:
                        if playing_track and playback['item']['album']['name'] != args.album:
                            if album_last_playing is not None and isinstance(sp, MacOSSpotifyClient):
                                try:
                                    sp.pause()
                                except RuntimeError as exc:
                                    logging.warning(f'Could not pause Spotify after album end: {exc}')
                            console.print('Album session ended: Spotify moved to a different album.')
                            break
                        if playing_track:
                            album_last_playing = time.monotonic()
                        elif album_last_playing is not None and time.monotonic() - album_last_playing >= ALBUM_IDLE_TIMEOUT:
                            console.print('Album session ended: Spotify has been idle for 30 seconds.')
                            break

                    if playing_track:
                        track = playback['item']
                        track_id = track['id']
                        progress_ms = int(playback.get('progress_ms', 0))
                        track_restarted = (
                            current_id is not None
                            and track_id == current_id
                            and progress_ms + 2000 < last_progress_ms
                        )
                        last_progress_ms = progress_ms

                        # Handle both a new ID and the same track wrapping to
                        # zero when Spotify repeat-one is enabled.
                        if track_id != current_id or track_restarted:
                            restart_local_playback = is_local_playback
                            if restart_local_playback:
                                # Freeze the new track immediately. Finalising the
                                # previous file can take seconds; rewinding here
                                # prevents that work from cutting off the intro.
                                sp.pause()
                                sp.seek(0)

                            # Stop current recording if any
                            if ffmpeg_process:
                                set_state(STATE_SWITCHING)
                                stop_monitor_stream()

                                with ffmpeg_lock:
                                    safely_stop_ffmpeg(ffmpeg_process)
                                    ffmpeg_process = None

                                if temp_file and current_track:
                                    result = finish_current_capture()
                                    if result['ok']:
                                        track_history.append({'name': current_track['name'], 'artist': current_track['artists'][0]['name'], 'size': result['size_mb'], 'status': 'ok'})
                                        session_tracks_ok += 1
                                        session_total_bytes += int(result['size_mb'] * 1024 * 1024)
                                    else:
                                        track_history.append({'name': current_track['name'], 'artist': current_track['artists'][0]['name'], 'size': 0, 'status': 'fail'})
                                        failed_recordings.append(current_track['name'])
                                    temp_file = None
                                    capture_clock = None

                            # Check for duplicates before starting recording
                            _, predicted_path = get_final_path(out_dir, track, naming_format, output_format)
                            
                            # 1. Check blocklist
                            is_blocked, block_reason = is_track_blocked(track, blocklist)
                            if is_blocked:
                                console.print(f"[yellow]Skipping Blocked Track: {track['name']} ({block_reason})[/yellow]")
                                logging.info(f"Skipped track {track['name']}: {block_reason}")
                                track_history.append({'name': track['name'], 'artist': track['artists'][0]['name'], 'size': 0, 'status': 'skip'})
                                set_state(STATE_SKIPPED)
                                current_track = track
                                current_id = track_id
                                current_track_id_ref = track_id
                                temp_file = None
                                if restart_local_playback:
                                    sp.play()
                                continue

                            # 2. Check duplicate
                            if predicted_path.exists() and not cfg['Recording'].getboolean('overwrite_existing'):
                                console.print(f"[yellow]Skipping Duplicate: {track['name']} - {track['artists'][0]['name']}[/yellow]")
                                logging.info(f"Skipping duplicate: {predicted_path.name}")
                                
                                track_history.append({'name': track['name'], 'artist': track['artists'][0]['name'], 'size': 0, 'status': 'skip'})
                                set_state(STATE_SKIPPED)
                                current_track = track
                                current_id = track_id
                                current_track_id_ref = track_id
                                temp_file = None
                                if restart_local_playback:
                                    sp.play()
                                continue

                            # Start new recording
                            # Safe mode must not declare a different rate or
                            # channel count than the already validated input.
                            sr = hw_sr
                            ch = hw_ch
                            bit_depth = cfg['Recording'].get('bit_depth', '24')

                            # On macOS, PortAudio is the single owner of the
                            # Loopback device and streams raw PCM into FFmpeg.
                            # AVFoundation dropped roughly 10-20% of the audio
                            # from this virtual input, while opening both APIs at
                            # once made the loss worse.
                            stop_monitor_stream()

                            # Create temp file
                            temp_file = out_dir / f".tmp_{uuid.uuid4().hex}.{output_format}"

                            # Build cross-platform FFmpeg command
                            if sys.platform == 'darwin':
                                cmd = [
                                    args.ffmpeg, '-y',
                                    '-f', 'f32le',
                                    '-ar', str(sr),
                                    '-ac', str(ch),
                                    '-i', 'pipe:0',
                                    '-ac', str(ch)
                                ]
                            else:
                                cmd = [
                                    args.ffmpeg, '-y',
                                    '-f', ffmpeg_input_fmt,
                                    '-thread_queue_size', '512',
                                    '-i', ffmpeg_device_arg,
                                    '-ac', str(ch)
                                ]
                            
                            cmd.extend(get_encoding_args(output_format, bit_depth, aac_encoder))
                            cmd.append(str(temp_file))

                            # Start FFmpeg
                            try:
                                with ffmpeg_lock:
                                    ffmpeg_process = subprocess.Popen(
                                        cmd,
                                        stdin=(
                                            subprocess.PIPE
                                            if sys.platform == 'darwin'
                                            else subprocess.DEVNULL
                                        ),
                                        stdout=subprocess.DEVNULL,
                                        stderr=ff_log_ptr
                                    )

                                if sys.platform == 'darwin':
                                    if not start_recording_stream(
                                        hw_idx, sr, ch, ffmpeg_process
                                    ):
                                        raise RuntimeError(
                                            "Could not start the PortAudio PCM capture pipe"
                                        )

                                if restart_local_playback:
                                    # The capture pipe must be live before the
                                    # first sample is played. The output file is
                                    # created only after FFmpeg has opened it.
                                    ready_deadline = time.monotonic() + 8.0
                                    while not temp_file.exists():
                                        if ffmpeg_process.poll() is not None:
                                            raise RuntimeError(
                                                f"FFmpeg exited before capture started "
                                                f"(code {ffmpeg_process.returncode})"
                                            )
                                        if time.monotonic() >= ready_deadline:
                                            raise RuntimeError(
                                                "Timed out waiting for FFmpeg capture readiness"
                                            )
                                        time.sleep(0.05)
                                    sp.play()

                                watchdog_proc_ref = ffmpeg_process
                                watchdog_file_ref = temp_file
                                current_track = track
                                current_id = track_id
                                current_track_id_ref = track_id

                                capture_clock = (
                                    CaptureTrackClock(sr)
                                    if restart_local_playback and output_format == 'flac' else None
                                )
                                set_state(STATE_RECORDING)
                                logging.info(f"Started recording: {track['name']} - {track['artists'][0]['name']}")

                            except Exception as e:
                                logging.error(f"Failed to start FFmpeg: {e}")
                                stop_monitor_stream()
                                with ffmpeg_lock:
                                    safely_stop_ffmpeg(ffmpeg_process)
                                    ffmpeg_process = None
                                if temp_file and temp_file.exists():
                                    try:
                                        temp_file.unlink()
                                    except Exception:
                                        pass
                                temp_file = None
                                if restart_local_playback:
                                    try:
                                        sp.play()
                                    except Exception:
                                        pass
                                set_state(STATE_ERROR, f"FFmpeg error: {e}")
                                failed_recordings.append(track['name'])
                                console.print(f'[red]Could not start recording: {escape(str(e))}[/red]')
                                stop_event.set()
                                break

                        elif capture_clock:
                            capture_clock.observe(progress_ms, playback_frames)

                        # Build UI display (cache file_size to ~1Hz instead of 10Hz)
                        now = time.time()
                        if now - last_file_size_check > 1.0:
                            if temp_file and temp_file.exists():
                                cached_file_size = round(temp_file.stat().st_size / (1024 ** 2), 2)
                            else:
                                cached_file_size = 0.0
                            last_file_size_check = now
                        file_size = cached_file_size

                        progress = playback.get('progress_ms', 0)
                        duration = track.get('duration_ms', 1)

                        dashboard = Table.grid(expand=True)

                        if get_state() == STATE_RECORDING:
                            rec_indicator = "[bold red]REC \u25cf[/bold red]"
                        elif get_state() == STATE_SKIPPED:
                            rec_indicator = "[bold yellow]SKIP \u23ed[/bold yellow]"
                        else:
                            rec_indicator = "[yellow]WAIT[/yellow]"

                        dashboard.add_row(Text.from_markup(f"{rec_indicator}  [bold cyan]{escape(track['name'])}[/bold cyan]"))
                        dashboard.add_row(Text(f"Artist: {track['artists'][0]['name']}", style="grey70"))
                        dashboard.add_row(Text(f"Album: {track['album']['name']}", style="grey70"))

                        dashboard.add_row(ProgressBar(total=duration, completed=progress, width=None))

                        if failed_recordings:
                            dashboard.add_row(Text(f"\u26a0\ufe0f Failed recordings: {len(failed_recordings)}", style="bold red"))

                        dashboard.add_section()

                        if cfg['UI'].getboolean('show_status_strip'):
                            safe_mode_active = cfg['Recording'].getboolean('force_safe_mode')
                            safe_tag = "[bold yellow](SAFE MODE) [/bold yellow]" if safe_mode_active else ""
                            minutes = int(progress / 60000)
                            seconds = int((progress / 1000) % 60)
                            time_str = f"{minutes:02d}:{seconds:02d}"

                            status_items = [output_format.upper()]
                            if cfg['QualityDisplay'].getboolean('show_sample_rate'):
                                display_sr = (
                                    FLAC_SAMPLE_RATE if output_format == 'flac'
                                    else M4A_SAMPLE_RATE if output_format == 'm4a' else sr
                                )
                                status_items.append(f"{display_sr}Hz")
                            if cfg['QualityDisplay'].getboolean('show_bit_depth'):
                                if output_format == 'flac':
                                    status_items.append(f"{bit_depth}-bit")
                                else:
                                    status_items.append(
                                        "320kbps"
                                    )
                            if cfg['QualityDisplay'].getboolean('show_channels'):
                                status_items.append(f"{ch}ch")

                            tech_info = " | ".join(status_items) if status_items else ""
                            status_line = f"{safe_tag}{tech_info} | {time_str} | {file_size}MB"
                            dashboard.add_row(Text.from_markup(f"\u2699\ufe0f {status_line}"))

                        if (
                            cfg['QualityDisplay'].getboolean('show_lr_meters')
                            and active_monitor_stream is not None
                        ):
                            show_peak = cfg['QualityDisplay'].getboolean('show_peak_hold')
                            dashboard.add_row(Text.from_markup(f"L {build_gradient_bar(smoothed_rms_l, peak_l, show_peak=show_peak)}"))
                            dashboard.add_row(Text.from_markup(f"R {build_gradient_bar(smoothed_rms_r, peak_r, show_peak=show_peak)}"))

                            if mono_warning_frames > 30:
                                dashboard.add_row(Text("[yellow]\u26a0\ufe0f Warning: Possible mono input detected[/yellow]"))

                        if active_monitor_stream is not None:
                            health = get_health_indicator(max(peak_l, peak_r))
                            dashboard.add_row(Text.from_markup(f"Signal Health: {health}"))
                        else:
                            dashboard.add_row(Text(
                                "Signal: FFmpeg capture active (meters unavailable)",
                                style="green"
                            ))

                        if cfg['Debug'].getboolean('show_debug_overlay'):
                            dashboard.add_section()
                            pid = ffmpeg_process.pid if ffmpeg_process else 'None'
                            state = get_state()
                            dashboard.add_row(Text.from_markup(
                                f"[dim]PID: {pid} | State: {state} | L={raw_l:.3f} R={raw_r:.3f} | Mono frames: {mono_warning_frames}[/dim]"
                            ))

                        dashboard.add_section()

                        # Session statistics strip
                        elapsed = time.time() - session_start_time
                        elapsed_str = f"{int(elapsed // 3600)}h {int((elapsed % 3600) // 60)}m {int(elapsed % 60)}s"
                        total_mb = round(session_total_bytes / (1024 ** 2), 1)
                        try:
                            disk_free = round(shutil.disk_usage(out_dir).free / (1024 ** 3), 1)
                            disk_str = f" | Disk Free: {disk_free} GB"
                        except Exception:
                            disk_str = ""
                        stats_line = f"\U0001f4ca Session: {session_tracks_ok} tracks | {total_mb} MB | {elapsed_str}{disk_str}"
                        dashboard.add_row(Text.from_markup(f"[dim]{stats_line}[/dim]"))

                        # Track history panel
                        if track_history:
                            history_table = Table.grid(expand=True)
                            for entry in track_history:
                                icon = "[green]\u2705[/green]" if entry['status'] == 'ok' else ("[yellow]\u23ed[/yellow]" if entry['status'] == 'skip' else "[red]\u274c[/red]")
                                size_str = f"{entry['size']}MB" if entry['status'] == 'ok' else ("DUP" if entry['status'] == 'skip' else "FAIL")
                                history_table.add_row(Text.from_markup(f"{icon} [dim]{escape(entry['artist'])}[/dim] - {escape(entry['name'])} [dim]{size_str}[/dim]"))
                            dashboard.add_row(Panel(history_table, title="Recent Recordings", border_style="dim"))

                        # Keyboard Shortcut Bar
                        shortcuts = "[bold][Q][/bold] Quit | [bold][D][/bold] Toggle Debug | [bold][F][/bold] Toggle Safe Mode"
                        dashboard.add_row(Text.from_markup(f"\n[dim]{shortcuts}[/dim]"))

                        if cfg['Diagnostics'].getboolean('enable_logging'):
                            logs = get_tail_logs(3)
                            if logs:
                                dashboard.add_row(Panel(Text(logs, style='dim'), title="System Log", border_style="dim"))

                        live.update(Panel(dashboard, title=f"SpytoRec v{SCRIPT_VERSION} - Recording", border_style="green"))

                    else:
                        # Not playing - cleanup if needed
                        if ffmpeg_process:
                            set_state(STATE_STOPPING)
                            stop_monitor_stream()

                            with ffmpeg_lock:
                                safely_stop_ffmpeg(ffmpeg_process)
                                ffmpeg_process = None

                            if temp_file and current_track:
                                result = finish_current_capture()
                                if result['ok']:
                                    track_history.append({'name': current_track['name'], 'artist': current_track['artists'][0]['name'], 'size': result['size_mb'], 'status': 'ok'})
                                    session_tracks_ok += 1
                                    session_total_bytes += int(result['size_mb'] * 1024 * 1024)
                                    logging.info(f"Saved: {current_track['name']}")
                                    console.print(f"[green]\u2713 Saved: {current_track['name']}[/green]")
                                    
                                    # Webhook Notification
                                    if cfg['Webhooks'].getboolean('notify_on_track_saved'):
                                        send_webhook(f"✅ **Saved:** `{current_track['artists'][0]['name']} - {current_track['name']}` ({result['size_mb']} MB)")
                                else:
                                    track_history.append({'name': current_track['name'], 'artist': current_track['artists'][0]['name'], 'size': 0, 'status': 'fail'})
                                    failed_recordings.append(current_track['name'])
                                    console.print(f"[red]\u2717 Failed to save: {current_track['name']}[/red]")

                            temp_file = None
                            current_track = None
                            capture_clock = None
                            current_id = None
                            current_track_id_ref = None
                            set_state(STATE_IDLE)

                        idle_dashboard = Table.grid(expand=True)
                        idle_dashboard.add_row(Text("\U0001f3b5 Spotify Paused", style="bold yellow"))
                        idle_dashboard.add_row(Text("Waiting for playback to start...", style="grey70"))

                        if failed_recordings:
                            idle_dashboard.add_section()
                            idle_dashboard.add_row(Text(f"\u26a0\ufe0f Failed recordings: {len(failed_recordings)}", style="bold red"))

                        idle_dashboard.add_section()

                        # Session statistics strip (Idle)
                        elapsed = time.time() - session_start_time
                        elapsed_str = f"{int(elapsed // 3600)}h {int((elapsed % 3600) // 60)}m {int(elapsed % 60)}s"
                        total_mb = round(session_total_bytes / (1024 ** 2), 1)
                        try:
                            disk_free = round(shutil.disk_usage(out_dir).free / (1024 ** 3), 1)
                            disk_str = f" | Disk Free: {disk_free} GB"
                        except Exception:
                            disk_str = ""
                        stats_line = f"\U0001f4ca Session: {session_tracks_ok} tracks | {total_mb} MB | {elapsed_str}{disk_str}"
                        idle_dashboard.add_row(Text.from_markup(f"[dim]{stats_line}[/dim]"))

                        # Track history panel (Idle)
                        if track_history:
                            history_table = Table.grid(expand=True)
                            for entry in track_history:
                                icon = "[green]\u2705[/green]" if entry['status'] == 'ok' else ("[yellow]\u23ed[/yellow]" if entry['status'] == 'skip' else "[red]\u274c[/red]")
                                size_str = f"{entry['size']}MB" if entry['status'] == 'ok' else ("DUP" if entry['status'] == 'skip' else "FAIL")
                                history_table.add_row(Text.from_markup(f"{icon} [dim]{escape(entry['artist'])}[/dim] - {escape(entry['name'])} [dim]{size_str}[/dim]"))
                            idle_dashboard.add_row(Panel(history_table, title="Recent Recordings", border_style="dim"))

                        # Keyboard Shortcut Bar
                        shortcuts = "[bold][Q][/bold] Quit | [bold][D][/bold] Toggle Debug | [bold][F][/bold] Toggle Safe Mode"
                        idle_dashboard.add_row(Text.from_markup(f"\n[dim]{shortcuts}[/dim]"))

                        if cfg['Diagnostics'].getboolean('enable_logging'):
                            idle_dashboard.add_section()
                            logs = get_tail_logs(3)
                            if logs:
                                idle_dashboard.add_row(Panel(Text(logs, style='dim'), title="System Log", border_style="dim"))

                        live.update(Panel(idle_dashboard, title=f"SpytoRec v{SCRIPT_VERSION}", border_style="blue"))

                    # Adaptive polling: less frequent when idle, moderate when recording
                    if playback and playback.get('is_playing'):
                        time.sleep(0.5)  # 2Hz during playback
                    else:
                        time.sleep(2.0)  # 0.5Hz when idle

                    # Keyboard Polling
                    if kb.kbhit():
                        key = kb.getch()
                        if key == 'q':
                            logging.info("User initiated graceful quit")
                            stop_event.set()
                        elif key == 'd':
                            cfg['Debug']['show_debug_overlay'] = str(not cfg['Debug'].getboolean('show_debug_overlay'))
                        elif key == 'f':
                            cfg['Recording']['force_safe_mode'] = str(not cfg['Recording'].getboolean('force_safe_mode'))
                            console.print("[yellow]Safe Mode toggled (will apply next track)[/yellow]")

                except SpotifyException as e:
                    logging.error(f"Spotify API error: {e}")
                    # Distinguish auth-dead from transient errors
                    if hasattr(e, 'http_status') and e.http_status == 401:
                        console.print("[red]Spotify authentication expired. Please restart to re-authenticate.[/red]")
                        logging.error("Spotify auth token expired (401). Manual restart required.")
                        time.sleep(5)
                        stop_event.set()
                    else:
                        last_error_time = handle_error_recovery(e, last_error_time, error_recovery_delay)

                except Exception as e:
                    logging.exception(f"Main loop error: {e}")
                    last_error_time = handle_error_recovery(e, last_error_time, error_recovery_delay)

    finally:
        # Q, Ctrl-C and SIGTERM must close the PCM pipe and save the current
        # recording before the session summary and atexit cleanup run.
        stop_event.set()
        stop_monitor_stream()
        with ffmpeg_lock:
            safely_stop_ffmpeg(ffmpeg_process)
            ffmpeg_process = None
        if temp_file and current_track:
            result = finish_current_capture()
            if result['ok']:
                session_tracks_ok += 1
                session_total_bytes += int(result['size_mb'] * 1024 * 1024)
            else:
                failed_recordings.append(current_track['name'])

        if ff_log_ptr != subprocess.DEVNULL:
            try:
                ff_log_ptr.close()
            except Exception:
                pass

        kb.set_normal_term()
        watchdog_thread.join(timeout=2)

        # Post-Session Summary
        elapsed = time.time() - session_start_time
        elapsed_str = f"{int(elapsed // 3600)}h {int((elapsed % 3600) // 60)}m {int(elapsed % 60)}s"
        total_mb = round(session_total_bytes / (1024 ** 2), 1)

        summary = Table(title="[bold cyan]SpytoRec Session Summary[/bold cyan]", show_header=False, expand=True)
        summary.add_column("Stat", style="yellow")
        summary.add_column("Value", style="green")

        summary.add_row("Duration:", elapsed_str)
        summary.add_row("Tracks:", f"{session_tracks_ok} recorded, {len(failed_recordings)} failed")
        summary.add_row("Total Size:", f"{total_mb} MB")
        summary.add_row("Format:", get_format_description(output_format, bit_depth, sr))
        summary.add_row("Output:", str(out_dir))

        console.print("\n")
        console.print(Panel(summary, border_style="cyan"))

        if failed_recordings:
            console.print(f"\n[yellow]Recording session completed with {len(failed_recordings)} failed tracks[/yellow]")
        else:
            console.print("\n[green]Recording session completed successfully![/green]")

        if cfg['Webhooks'].getboolean('notify_on_session_end'):
            fail_str = f" ({len(failed_recordings)} failed)" if failed_recordings else ""
            msg = (
                f"🏁 **Session Completed**\n"
                f"- **Duration:** {elapsed_str}\n"
                f"- **Tracks:** {session_tracks_ok} recorded{fail_str}\n"
                f"- **Total Size:** {total_mb} MB"
            )
            send_webhook(msg)


if __name__ == "__main__":
    signal.signal(signal.SIGINT, signal_handler)
    signal.signal(signal.SIGTERM, signal_handler)
    atexit.register(cleanup_resources)
    try:
        main()
    except KeyboardInterrupt:
        stop_event.set()
        console.print("\n[yellow]Shutdown complete.[/yellow]")
        sys.exit(0)
    except Exception as e:
        console.print(f"\n[red]Fatal error: {e}[/red]")
        logging.exception("Fatal error")
        sys.exit(1)
