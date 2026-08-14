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
- ⚙️ M4A/AAC-LC and MP3 encoding at 320 kbit/s
- ⚙️ Background Finalization for smooth capture
- 📁 File Organization: Automatically sort by Artist/Album
- 🛡️ Duplicate Detection & Auto-Skip via Blocklist
- 💬 Rich Terminal UI with Cross-Platform Keyboard Shortcuts
- 🔔 Webhook Notifications for session monitoring
- 🖥️ Cross-Platform: Windows, macOS, Linux

---

## 💻 Installation Guides

### 🪟 Windows

1. Install **Python 3.7+** from [python.org](https://www.python.org/downloads/windows/)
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

1. Install **Python 3.7+** (via [Homebrew](https://brew.sh/) or [python.org](https://www.python.org/downloads/macos/))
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
   pip install -r requirements.txt
   ```
6. Run the script and select the virtual input when prompted:
   ```bash
   python SpytoRec_v8.0.0.py
   ```

On macOS, SpytoRec reads playback state and track metadata directly from the
local Spotify app, so Spotify developer API credentials are optional. macOS may
ask once for permission to let Terminal control Spotify. If API credentials are
present in `config.ini`, the Spotify Web API is used instead.

---

### 🐧 Linux (PulseAudio)

1. Install **Python 3.7+**, `ffmpeg`, and `pavucontrol`:
   ```bash
   sudo apt update && sudo apt install python3 ffmpeg pavucontrol python3-pip
   pip install spotipy requests mutagen rich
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
   python3 SpytoRec_v8.0.0.py
   ```

---

## 🛠️ Usage & CLI

```bash
python SpytoRec_v8.0.0.py [--format {m4a,mp3,flac}] [--ffmpeg PATH]
```

By default, recordings use M4A with AAC-LC at 320 kbit/s. This is the
recommended portable format for Spotify's "Very high" quality setting. On
macOS, SpytoRec uses Apple's AudioToolbox AAC encoder when FFmpeg provides it;
other platforms fall back to FFmpeg's native AAC encoder.

Use `--format` to override the configured format for one session:

---

## 🧪 Example Commands

```bash
python SpytoRec_v8.0.0.py               # M4A by default
python SpytoRec_v8.0.0.py --format mp3  # MP3 at 320 kbit/s
python SpytoRec_v8.0.0.py --format flac # Lossless archive output
```

---

## 📁 Output Features

- Tracks saved in chosen format and directory
- M4A, MP3, and FLAC include embedded metadata and album art
- Duplicate checking by track ID and filename
- Metadata includes artist, album, and title
- M4A files are finalized for fast, portable playback

---

## 💡 Troubleshooting

| Issue | Solution |
|---|---|
| No sound recorded | Verify Spotify is routed to the selected virtual input |
| Device not found | Press Space during startup to rescan and select the device again |
| Beginning cut off | Start SpytoRec while Spotify is paused at the beginning, then press Play |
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
