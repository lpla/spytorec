# 🎙️ SpytoRec – Spotify Track Recorder

**SpytoRec** is a powerful, CLI-based tool to record your currently playing Spotify tracks in real-time, automatically split them, embed metadata (title, artist, album, cover art), and organize them in your personal music library.

> ✅ Intended strictly for **personal archival use only**.

---

## ⚠️ Legal Disclaimer

> **This tool is for personal, non-commercial use.**
>  
> Recording copyrighted content from Spotify may violate their [Terms of Service](https://www.spotify.com/legal/end-user-agreement/) or local copyright laws.  
> You are solely responsible for your usage. The developers of this tool assume **no liability**.

---

## ✨ Features

- 🎵 Real-Time Recording (M4A/AAC, MP3, or FLAC)
- 🎯 Track splitting from Spotify playback state and metadata
- 🎼 Metadata Embedding: title, artist, album, and cover art
- ⚙️ Default FLAC at 24-bit/44.1 kHz; optional M4A/AAC-LC and MP3 at 320 kbit/s
- ⚙️ Background Finalization for smooth capture
- 📁 File Organization: Automatically sort by Artist/Album
- 🛡️ Duplicate Detection & Auto-Skip via Blocklist
- 💬 Rich Terminal UI with Cross-Platform Keyboard Shortcuts
- 🔔 Webhook Notifications for session monitoring
- 🖥️ Cross-Platform: Windows, macOS, Linux

---

## 💻 Installation Guides

### 🪟 Windows

1. Install **Python 3.10+** from [python.org](https://www.python.org/downloads/windows/)
2. Install **FFmpeg**:
   - Download from [gyan.dev FFmpeg builds](https://www.gyan.dev/ffmpeg/builds/)
   - Extract it and add the `/bin` folder to your `PATH`
3. Install **VB-Audio Cable** from [vb-audio.com](https://vb-audio.com/Cable/)
4. Clone the repo and install requirements:
   ```bash
   git clone https://github.com/YOUR_USERNAME/SpytoRec.git
   cd SpytoRec
   pip install -r requirements.txt
   ```
5. Set Spotify output to **CABLE Input**, and run:
   ```bash
   python SpytoRec_v8.0.0.py
   ```

---

### 🍏 macOS

1. Install **Python 3.10+** (3.12+ recommended, via [Homebrew](https://brew.sh/) or [python.org](https://www.python.org/downloads/macos/))
2. Install **FFmpeg**:
   ```bash
   brew install ffmpeg
   ```
3. Install a virtual audio device such as **Loopback** or **BlackHole (2ch)**
4. Route Spotify to that virtual device
5. Clone and install dependencies:
   ```bash
   git clone https://github.com/YOUR_USERNAME/SpytoRec.git
   cd SpytoRec
   python3 -m venv .venv
   source .venv/bin/activate
   python -m pip install -r requirements.txt
   ```
6. Run the script. If Loopback exposes an input named **Spotify output for
   recordings**, SpytoRec selects it automatically:
   ```bash
   python SpytoRec_v8.0.0.py
   ```

On macOS, SpytoRec reads playback state and track metadata directly from the
local Spotify app, so Spotify developer API credentials are optional. macOS may
ask once for permission to let Terminal control Spotify. If API credentials are
present in `config.ini`, the Spotify Web API is used instead.

---

### 🐧 Linux (PulseAudio)

1. Install **Python 3.10+**, `ffmpeg`, and `pavucontrol`:
   ```bash
   sudo apt update && sudo apt install python3 ffmpeg pavucontrol python3-pip
   ```
2. Load PulseAudio null sink:
   ```bash
   pactl load-module module-null-sink sink_name=spytorec_sink
   ```
3. Set Spotify output to **Monitor of spytorec_sink** using `pavucontrol`
4. Clone repo and run:
   ```bash
   git clone https://github.com/YOUR_USERNAME/SpytoRec.git
   cd SpytoRec
   python3 -m venv .venv
   source .venv/bin/activate
   python -m pip install -r requirements.txt
   python3 SpytoRec_v8.0.0.py
   ```

---

## 🛠️ Usage & CLI

```bash
python SpytoRec_v8.0.0.py [--format {m4a,mp3,flac}] [--ffmpeg PATH]
```

New configurations default to **FLAC, 24-bit, 44.1 kHz, stereo**, matching
[Spotify Premium's maximum lossless format](https://support.spotify.com/uk/article/lossless-audio-quality/).
FLAC uses a variable bitrate, so there is no 320 kbit/s cap. The FLAC path does
not attenuate, normalize or remove silence. Existing configurations retain
their chosen format: set `output_format = flac` and `bit_depth = 24` in the
`[Recording]` section of `config.ini` to switch an existing installation.

On macOS, the input is requested at a native 44.1 kHz. If only another input
rate works, the recorder logs the fallback and FFmpeg resamples FLAC output
to 44.1 kHz. Input and PCM pipe channel counts always agree and are limited
to the first two channels of the selected interface.

This records decoded audio from the virtual device. FLAC preserves that
captured PCM, but does not recover the original Spotify FLAC file or verify
the source's quality. Select Lossless in Spotify; volume, normalization, EQ,
crossfade, device mixing and sample-rate conversion can all alter the PCM
before it reaches the recorder. For source fidelity, disable those effects,
use unity volume and route only Spotify into a 44.1 kHz Loopback device.

M4A remains available as AAC-LC at 320 kbit/s and 44.1 kHz with 1 dB of
encoding headroom. macOS prefers Apple's AudioToolbox encoder; other systems
fall back to FFmpeg's native AAC encoder. MP3 remains at 320 kbit/s.

The configured input is resolved by name instead of trusting PortAudio's
numeric index, which can change after a reboot or after connecting hardware.
The initial default is **Spotify output for recordings**; the singular spelling
**Spotify output for recording** is accepted too. To choose another input,
press Space during the five-second startup prompt, enter the number shown in
the hardware table, and press Enter. Pressing Enter without a number accepts
the recommended Loopback input when it is available.

On macOS, SpytoRec pauses and rewinds each newly detected track until FFmpeg is
ready, so track intros are not lost. The local adapter checks that Spotify's
track ID, title and number agree across playback reads before acting on a
transition. Repeats of the same Spotify track are also recognized as a
boundary. Local macOS FLAC sessions align Spotify's playback position to the
captured sample count and remove the trailing audio picked up while the
player changes track. A nearby interval of digital silence takes precedence
over the clock estimate. Kept samples are encoded losslessly and startup
pre-roll is retained. Gapless transitions without a silence interval depend
on the accuracy of Spotify's playback clock. A discontinuity such as a
manual seek invalidates the estimated boundary for that capture.
M4A uses its existing duration cap.

During recording, one PortAudio stream owns the virtual input and sends the same
PCM blocks to both the dashboard meters and FFmpeg. This avoids FFmpeg's
AVFoundation packet loss with Loopback as well as the worse failure caused by
opening the device through two capture APIs at once.

Use `--format` to override the configured format for one session. For an
unattended album, queue it in Spotify, run `python SpytoRec_v8.0.0.py --album
"Album title"`, and start playback. Tracks go into a single album folder.
Once the session starts, it ends when Spotify starts a different album or
when no song is playing for 30 seconds. On macOS, the local Spotify adapter
pauses playback if Spotify starts a different album.

---

## 🧪 Example Commands

```bash
python SpytoRec_v8.0.0.py               # FLAC 24-bit/44.1 kHz by default
python SpytoRec_v8.0.0.py --format mp3  # MP3 at 320 kbit/s
python SpytoRec_v8.0.0.py --format m4a  # AAC-LC at 320 kbit/s
```

After opening a new terminal on macOS/Linux, activate the environment again
with `source .venv/bin/activate`, or run `.venv/bin/python SpytoRec_v8.0.0.py`.

---

## 📁 Output Features

- Tracks saved in chosen format and directory
- M4A, MP3, and FLAC include embedded metadata and album art
- Duplicate checking by track ID and filename
- Metadata includes title, track artist, album, and track number, with album
  artists, disc number, and release date where the playback source supplies them
- M4A files are finalized for fast, portable playback
- Quitting or pausing finalizes the current recording. Substantially shorter
  recordings receive a `.partial` suffix and do not block a later full recording.
- Capture losses stop the session instead of being silently accepted. Files
  that fail finalization are retained as `.tmp_*` files for recovery.

## Dependency maintenance and checks

`requirements.txt` contains supported version ranges; Python 3.10+ is required
by the current Requests/Mutagen dependencies. `requirements-lock.txt` records
the full environment tested on macOS with Python 3.13, including NumPy 2.5.5
and sounddevice 0.5.6. Use Python 3.12+ with that lock file:

```bash
python -m pip install -r requirements-lock.txt
python -m pip check
python -m unittest discover -s tests -v
```

The regression checks require FFmpeg and cover exact 24-bit FLAC round trips,
resampling duration/pitch, input failures, metadata, recovery and quitting
during a recording. External Spotify playback and hardware are simulated in
the main-loop check; the encoder and generated audio files are real.

---

## 💡 Troubleshooting

| Issue | Solution |
|---|---|
| No sound recorded | Verify Spotify is routed to the selected virtual input |
| Device not found | Press Space during startup to rescan and select the device again |
| Beginning cut off | On macOS, leave Spotify under SpytoRec control; each new track is rewound before capture |
| M4A is not supported by the player | Run with `--format mp3` |
| Corrupted duration | Check `spyto_ffmpeg.log` and confirm FFmpeg stopped cleanly |

---

## 🤝 Contributing

Pull requests and stars ⭐ are welcome!  
Fork the repo, give it a star, and help build more useful tools for personal music archiving!

---

## 🙏 Contributors

| Contributor | Contribution |
|---|---|
| [@electrodics-ship-it](https://github.com/electrodics-ship-it) | V8.0.0 optimized build — real-time audio metering, state machine, watchdog, rotating logs, 24-bit FLAC, and cross-platform improvements ([#6](https://github.com/Danidukiyu/spytorec/issues/6)) |

---

## 📜 License

This project is licensed under **MIT License**  
See [LICENSE](LICENSE) for details.

---

### 👤 Author

**@Darkphoenix**   
GitHub: [github.com/Danidukiyu](https://github.com/Danidukiyu)
