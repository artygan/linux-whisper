# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## Project Overview

Linux Whisper Dictation — a local, privacy-respecting voice-to-text tool for Linux. Press a hotkey (default: Ctrl+Space), speak, and transcribed text is typed at the cursor in any application. Works on both X11 and Wayland (including GNOME). No cloud APIs or internet needed after initial model download.

## Running

```bash
./run.sh                                    # Run directly from terminal
systemctl --user start whisper-dictate      # Via systemd service
systemctl --user status whisper-dictate     # Check status
journalctl --user -u whisper-dictate -f     # View logs
```

First run downloads the Whisper model (~150MB for base.en). No test suite or linter is configured.

## Installation

```bash
./install.sh   # Installs system deps, sets up permissions, creates venv, enables systemd services
```

This handles (Arch via `pacman`, Debian/Ubuntu via `apt`, auto-detected from `/etc/os-release`): system packages (ydotool, portaudio, ffmpeg), `input` group membership, udev rules for `/dev/uinput`, ydotoold service, Python venv with pip deps, and the whisper-dictate systemd user service.

## Architecture

**Main process** (`whisper_dictate.py`, ~1250 lines) running as a systemd user daemon to keep the Whisper model warm in memory. Two GTK/D-Bus helpers run as child processes and talk to it over newline-delimited JSON on stdin/stdout (protocol in each file's docstring):

- `overlay.py` — floating status pill (recording / processing / done / error)
- `tray.py` — KDE StatusNotifierItem tray icon with a menu (pause, record, overlay, sound, open config, quit)

Logs go to stdout and `~/.local/state/linux-whisper/whisper-dictate.log` (module-level `print` is overridden to log). A lock file in `$XDG_RUNTIME_DIR` allows only one instance.

### Core Pipeline

1. **Hotkey detection** — `python-evdev` reads keyboard events at the kernel level (bypasses Wayland security model)
2. **Audio capture** — `RealtimeSTT` with VAD (Silero + WebRTC) for automatic silence detection
3. **Transcription** — `faster-whisper` (local OpenAI Whisper), model kept loaded in memory
4. **Text injection** — `ydotool` via `/dev/uinput` (kernel-level, works everywhere), with clipboard fallback

### Key Design Decisions

- **evdev for hotkeys**: Only method that detects key-release on Wayland (needed for push-to-talk). Requires `input` group.
- **ydotool for typing**: Only text injection method that works on GNOME Wayland. Falls back to wl-copy/xclip + paste.
- **Non-ASCII text goes through the clipboard**: `ydotool type` silently drops non-ASCII (e.g. Cyrillic), so `type_text` pastes it instead. Modifiers are released before typing so a still-held Ctrl doesn't turn letters into shortcuts.
- **Session model**: hotkey press starts a session (`is_recording` + `is_processing`); the `record()` loop calls `recorder.text()` once per phrase and continues only while the user is still talking. VAD ends a phrase after `post_speech_silence_duration`; a watchdog cuts phrases longer than `max_segment_seconds`. A second hotkey press stops (transcribes) or cancels (no speech yet). `threading.Lock` guards the state.
- **RealtimeSTT re-arms itself**: in 1.x (checked 1.0.4 and 1.2.0) every `text()` turns on `continuous_listening`, so the recorder starts new recordings on any sound — including right after a manual stop. `_drop_unrequested_recording()` discards such a recording at session end, and the `_on_recording_start/stop` callbacks ignore recordings outside a session. This touches RealtimeSTT internals, hence the exact version pin in `requirements.txt`; re-check `core/lifecycle.py` before bumping it.
- **Microphone off between sessions**: `set_microphone(False)` after each session so VAD can't trigger in the background. With `input_device_index` set, audio is captured directly via PyAudio and fed only while a session is active.
- **All keyboards + hotplug**: every evdev device with letter keys is read (ydotool's virtual device excluded). `run_hotkey_listener` polls `/dev/input` every 30s for added/removed devices; a read error on unplug rescans immediately.

### Code Structure in whisper_dictate.py

Sections are marked `# ============ <Name> ============`; navigate by them, not line numbers.

- **Logging / Configuration**: rotating log, `DEFAULT_CONFIG` merged with `config.json`
- **Input Simulation**: `detect_input_method`, `type_text`, clipboard fallback
- **Sound Feedback / Desktop Notifications**: `play_sound`, `notify`
- **Visual Overlay / KDE System Tray**: `OverlayClient`, `TrayClient` — subprocess wrappers for `overlay.py` / `tray.py`
- **Audio Health Monitor**: `AudioHealthMonitor` — background microphone connectivity check
- **Main Recorder**: `WhisperDictation` — RealtimeSTT setup, `toggle_recording`, session loop, watchdog
- **Hotkey Listener (evdev)**: hotkey parsing, `find_keyboard_devices`, `run_hotkey_listener` (300ms debounce, hotplug)
- **Single-Instance Lock / Main**: `main()` wires recorder, overlay, tray and the listener

## Configuration

`config.json` keys (defaults in `DEFAULT_CONFIG`): `hotkey` (e.g. `"<ctrl>+space"`, `"ctrl+space"`, modifier-only `"rctrl"`), `model` (tiny.en/base.en/small.en/medium.en/large-v3), `language`, `input_method` (auto/ydotool/xdotool/wtype/clipboard), `sound_feedback`, `input_device_index`, `input_gain`, `device` (cpu/cuda), `compute_type`, `overlay`, `overlay_position`, `silero_sensitivity`, `silero_deactivity_detection`, `webrtc_sensitivity`, `post_speech_silence_duration`, `max_segment_seconds`, `log_max_mb`, `log_backup_count`. `continuous_mode` is in the defaults but unused.

## Dependencies

Python (in `requirements.txt`): `RealtimeSTT[faster-whisper]==1.2.0` (pinned, see above; installed with `--ignore-requires-python` because it declares `<3.13`), `evdev`, `onnxruntime`, `packaging`, `silero-vad`. System: ydotool, portaudio, ffmpeg, wl-clipboard (Wayland) or xdotool/xclip (X11); PyGObject + Cairo for overlay/tray.
