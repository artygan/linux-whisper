# Linux Whisper Dictation

A local voice-to-text tool for Linux. Press a hotkey, speak, and it types what you said at your cursor — in any app (browser, editor, terminal, etc.).

Works on both X11 and Wayland (including GNOME).

## Features

- Local transcription using Whisper (no cloud, no API keys), on CPU or CUDA GPU
- Types directly at cursor in any focused application
- Works on Wayland (GNOME, KDE, Sway, Hyprland) and X11
- Listens on every connected keyboard; hot-plugged keyboards are picked up automatically
- Floating status overlay and KDE system tray icon
- Audio feedback for start/stop
- Configurable hotkey and model size
- Clipboard fallback if direct typing fails (and for non-ASCII text, e.g. Cyrillic)

## Quick Start

```bash
git clone <repo-url> ~/dev/linux-whisper
cd ~/dev/linux-whisper
./install.sh    # Installs deps, sets up permissions
# Log out and back in (required for input group)
./run.sh        # Start dictating
```

## Requirements

### System Dependencies

The install script handles these automatically, but for reference:

**Arch Linux (CachyOS, Manjaro, EndeavourOS):**
```bash
sudo pacman -S --needed python python-pip base-devel portaudio ffmpeg ydotool \
    wl-clipboard libnotify libpulse sound-theme-freedesktop
# X11 session instead of Wayland: xdotool xclip rather than wl-clipboard
```
`base-devel` is needed because PyAudio is compiled during `pip install`.
If the system Python is too new for a dependency wheel, use an older one:
`PYTHON=python3.13 ./install.sh`.

**Ubuntu/Debian:**
```bash
sudo apt install python3-pip python3-venv portaudio19-dev ffmpeg ydotool wl-clipboard
```

### Permissions (handled by install.sh)

Both hotkey detection (evdev) and text injection (ydotool) require kernel-level access:

1. **input group** — your user must be in the `input` group
2. **uinput device** — `/dev/uinput` must be accessible to the `input` group
3. **ydotoold daemon** — must be running as a user service

```bash
# The install script does all of this, but manually:
sudo usermod -aG input $USER
echo 'KERNEL=="uinput", MODE="0660", GROUP="input"' | sudo tee /etc/udev/rules.d/99-uinput.rules
sudo udevadm control --reload-rules && sudo udevadm trigger
systemctl --user enable --now ydotoold.service
# Log out and back in
```

## Usage

`install.sh` sets up a systemd user service that starts on login and keeps the model loaded:

```bash
systemctl --user status whisper-dictate     # Check status
systemctl --user restart whisper-dictate    # Apply config/code changes
journalctl --user -u whisper-dictate -f     # Follow output
```

Or run it in a terminal (stop the service first — only one instance can run):

```bash
./run.sh
```

First run downloads the Whisper model (~150MB for base.en, ~3GB for large-v3).
Logs are also written to `~/.local/state/linux-whisper/whisper-dictate.log`.

### Controls

- **Ctrl+Space** (default): start recording
- Recording stops automatically after `post_speech_silence_duration` of silence (VAD); if you keep talking, the session continues with the next phrase
- Press the hotkey again to stop now (what you said is transcribed) or to cancel if no speech was detected yet
- Long speech is cut and transcribed every `max_segment_seconds`
- Transcribed text is typed at your cursor in the focused app
- Tray menu: pause/resume dictation, start/stop recording, toggle overlay and sounds, open config, quit

### Keyboards

The hotkey works on every keyboard that exposes letter keys (built-in, USB, Bluetooth); the ydotool virtual device is ignored. An unplugged keyboard is dropped at once; a newly connected one is picked up within 30 seconds.

## Configuration

Edit `config.json` (missing keys fall back to the defaults below), then restart the service:

```json
{
  "hotkey": "<ctrl>+space",
  "model": "base.en",
  "language": "en",
  "input_method": "auto",
  "sound_feedback": true,
  "input_device_index": null,
  "input_gain": 1.0,
  "device": "cpu",
  "compute_type": "int8",
  "overlay": true,
  "overlay_position": "bottom",
  "silero_sensitivity": 0.4,
  "silero_deactivity_detection": true,
  "webrtc_sensitivity": 3,
  "post_speech_silence_duration": 0.6,
  "max_segment_seconds": 30,
  "log_max_mb": 2,
  "log_backup_count": 1
}
```

| Key | Meaning |
|-----|---------|
| `language` | Speech language code (`en`, `uk`, ...) |
| `input_device_index` | PyAudio device index to capture from directly, `null` for the system default |
| `input_gain` | Software gain on captured audio (only with `input_device_index`) |
| `device` / `compute_type` | `cpu` + `int8`, or `cuda` + `float16` for an NVIDIA GPU |
| `overlay` / `overlay_position` | Floating status pill, `bottom` or `top` |
| `silero_sensitivity`, `webrtc_sensitivity`, `silero_deactivity_detection` | Voice activity detection tuning |
| `post_speech_silence_duration` | Seconds of silence that end a phrase |
| `max_segment_seconds` | Longest chunk transcribed at once |
| `log_max_mb` | Maximum total size of rotated log files in MB (default: `2`) |
| `log_backup_count` | Number of rotated backup log files to keep (default: `1`) |

### Model Options

| Model | Size | Speed | Accuracy |
|-------|------|-------|----------|
| `tiny.en` | ~75MB | Fastest | Good |
| `base.en` | ~150MB | Fast | Better |
| `small.en` | ~500MB | Medium | Great |
| `medium.en` | ~1.5GB | Slow | Excellent |
| `large-v3` | ~3GB | Slowest | Best |

`.en` models understand English only; for other languages use `large-v3` (or the multilingual `tiny`/`base`/`small`/`medium`).

### Input Methods

| Method | X11 | Wayland (GNOME) | Wayland (wlroots) |
|--------|-----|-----------------|-------------------|
| `ydotool` | Yes | Yes | Yes |
| `xdotool` | Yes | No | No |
| `wtype` | No | No | Yes |
| `clipboard` | Yes | Yes | Yes |

`auto` picks the best method for your session. Falls back to clipboard paste if typing fails. ydotool can only type ASCII, so non-ASCII text (e.g. Cyrillic) is always pasted via the clipboard.

### Hotkey Format

Examples: `<ctrl>+space`, `ctrl+space`, `<ctrl>+<shift>+d`, `<super>+v`, `<alt>+<shift>+r`

A single modifier works on its own, e.g. `rctrl` (right Ctrl) or `alt`. Supported keys: letters, digits, `f1`–`f12`, `space`, `enter`, `tab`, `esc`, arrows and other navigation keys.

## How It Works

1. **Hotkey detection** via `python-evdev` — reads keyboard events at the kernel level (works on X11 and Wayland)
2. **Audio capture** via RealtimeSTT (pinned to 1.2.0) — records until voice activity stops
3. **Transcription** via faster-whisper — local Whisper model, no cloud
4. **Text injection** via `ydotool` — types at cursor via uinput (kernel-level, below compositor)
5. **Clipboard fallback** — if ydotool typing fails, copies to clipboard and pastes with Ctrl+V

## Troubleshooting

### "No keyboard devices found"
You need to be in the `input` group:
```bash
sudo usermod -aG input $USER
# Log out and back in
```

### ydotool "failed to open uinput device"
The udev rule for `/dev/uinput` is missing or permissions aren't applied:
```bash
# Check current permissions
ls -la /dev/uinput
# Should be: crw-rw---- root input

# If not, re-run install.sh or:
echo 'KERNEL=="uinput", MODE="0660", GROUP="input"' | sudo tee /etc/udev/rules.d/99-uinput.rules
sudo udevadm control --reload-rules && sudo udevadm trigger
```

### ydotoold not running
```bash
systemctl --user status ydotoold
systemctl --user start ydotoold
```

### Audio not working
```bash
arecord -l  # List audio devices
```

### Hotkey does nothing on a just-connected keyboard
New keyboards are picked up within 30 seconds. Check the log for `Re-listening on: ...` to see which keyboards are in use.

## Architecture

See [RESEARCH.md](RESEARCH.md) for detailed analysis of alternatives and design decisions.

## License

MIT
