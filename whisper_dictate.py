#!/usr/bin/env python3
"""
Linux Whisper Dictation
A voice-to-text tool that types what you say at the cursor in any application.

Usage:
    python whisper_dictate.py

Default hotkey: Ctrl+Space (toggle recording)
Requires: input group membership for hotkey detection and text injection.
"""

import shutil
import subprocess
import threading
import sys
import os
import json
import select
import time
import ctypes
import fcntl
import signal
import logging
from logging.handlers import RotatingFileHandler
from pathlib import Path

# Suppress noisy multiprocessing.resource_tracker semaphore warnings on fast exit
os.environ.setdefault("PYTHONWARNINGS", "ignore::UserWarning:multiprocessing.resource_tracker")

# ============ Configuration ============

CONFIG_PATH = Path(__file__).parent / "config.json"
DEFAULT_CONFIG = {
    "hotkey": "<ctrl>+space",
    "model": "base.en",          # tiny.en, base.en, small.en, medium.en, large-v3
    "language": "en",
    "input_method": "auto",       # auto, ydotool, xdotool, wtype, clipboard
    "sound_feedback": True,
    "continuous_mode": False,
    "input_device_index": None,   # PyAudio device index, or null for default
    "input_gain": 1.0,            # Software gain multiplier on captured audio (clamped to int16)
    "device": "cpu",              # cpu, cuda
    "compute_type": "int8",       # int8, float16, int8_float16, float32
    "overlay": True,              # Show floating macOS-style status pill
    "overlay_position": "bottom", # bottom, top
    "silero_sensitivity": 0.4,
    "silero_deactivity_detection": True,
    "webrtc_sensitivity": 3,
    "post_speech_silence_duration": 0.6,
    "max_segment_seconds": 30,    # split long utterances into chunks (like Claude)
    "log_max_mb": 2,              # max total size of rotated log files in MB
    "log_backup_count": 1,        # number of rotated backup files to keep
}

def load_config():
    if CONFIG_PATH.exists():
        with open(CONFIG_PATH) as f:
            user_config = json.load(f)
            return {**DEFAULT_CONFIG, **user_config}
    return DEFAULT_CONFIG

def save_default_config():
    if not CONFIG_PATH.exists():
        with open(CONFIG_PATH, 'w') as f:
            json.dump(DEFAULT_CONFIG, f, indent=2)
        print(f"Created config file: {CONFIG_PATH}")

config = load_config()

# ============ Logging (CLI + rotating file) ============

LOG_DIR = Path(os.environ.get("XDG_STATE_HOME", Path.home() / ".local" / "state")) / "linux-whisper"
LOG_PATH = LOG_DIR / "whisper-dictate.log"

def _setup_logging(cfg):
    LOG_DIR.mkdir(parents=True, exist_ok=True)
    logger = logging.getLogger("whisper_dictate")
    logger.setLevel(logging.INFO)
    logger.propagate = False
    fmt = logging.Formatter("%(asctime)s.%(msecs)03d %(message)s", datefmt="%Y-%m-%d %H:%M:%S")

    max_mb = max(0.1, float(cfg.get("log_max_mb", DEFAULT_CONFIG["log_max_mb"])))
    backup_count = max(0, int(cfg.get("log_backup_count", DEFAULT_CONFIG["log_backup_count"])))
    max_bytes = max(1024, int(max_mb * 1024 * 1024) // (backup_count + 1))

    # Remove excess rotated backups left over from a higher backup_count setting
    prefix = f"{LOG_PATH.name}."
    for old_log in LOG_DIR.glob(f"{prefix}*"):
        suffix = old_log.name[len(prefix):]
        if suffix.isdigit() and int(suffix) > backup_count:
            try:
                old_log.unlink()
            except OSError:
                pass

    file_handler = RotatingFileHandler(
        LOG_PATH, maxBytes=max_bytes, backupCount=backup_count, encoding="utf-8"
    )
    file_handler.setFormatter(fmt)

    stream_handler = logging.StreamHandler(sys.stdout)
    stream_handler.setFormatter(fmt)

    logger.addHandler(file_handler)
    logger.addHandler(stream_handler)
    return logger

_logger = _setup_logging(config)

def print(*args, **kwargs):  # noqa: A001
    sep = kwargs.get("sep", " ")
    msg = sep.join(str(a) for a in args)
    _logger.info(msg)

# Suppress noisy ALSA/JACK error messages from PortAudio during device enumeration.
# These are harmless warnings about unavailable sound servers (e.g. JACK not running).
try:
    _asound = ctypes.cdll.LoadLibrary("libasound.so.2")
    _ALSA_ERR_HANDLER = ctypes.CFUNCTYPE(None, ctypes.c_char_p, ctypes.c_int,
                                          ctypes.c_char_p, ctypes.c_int, ctypes.c_char_p)
    _alsa_noop = _ALSA_ERR_HANDLER(lambda *_: None)
    _asound.snd_lib_error_set_handler(_alsa_noop)
except Exception:
    pass

# ============ Input Simulation ============

def detect_input_method():
    """Detect the best input method for the current environment."""
    session_type = os.environ.get("XDG_SESSION_TYPE", "").lower()

    if session_type == "wayland":
        if _has_cmd("ydotool"):
            return "ydotool"
        if _has_cmd("wtype"):
            return "wtype"

    if _has_cmd("xdotool"):
        return "xdotool"
    if _has_cmd("ydotool"):
        return "ydotool"

    return None

def _has_cmd(cmd):
    return shutil.which(cmd) is not None

_MODIFIER_KEYCODES = (29, 97, 42, 54, 56, 100, 125, 126)  # L/R ctrl, shift, alt, meta

def _release_modifiers_ydotool():
    """Force-release every modifier so injected text isn't read as Ctrl/Alt/etc shortcuts.

    Why: ydotool has no --clearmodifiers; if the user's hotkey (e.g. rctrl) is still
    held when typing starts, every letter becomes a shortcut (Ctrl+T opens a tab, etc.).
    """
    try:
        subprocess.run(
            ["ydotool", "key"] + [f"{kc}:0" for kc in _MODIFIER_KEYCODES],
            check=False, timeout=2,
        )
    except (FileNotFoundError, subprocess.TimeoutExpired):
        pass

def type_text(text, method=None):
    """Type text at cursor using the appropriate tool. Returns True on success."""
    if not text.strip():
        return True

    method = method or config.get("input_method", "auto")
    if method == "auto":
        method = detect_input_method()

    # Give the user time to release the hotkey so it doesn't shortcut-modify the output,
    # then explicitly release every modifier for good measure.
    time.sleep(0.15)
    if method in ("ydotool", "clipboard"):
        _release_modifiers_ydotool()

    if method == "clipboard":
        print(f"[TYPE] Typing {len(text)} chars via clipboard")
        return _type_via_clipboard(text)

    if not method:
        print(f"[WARN] No input method available. Install ydotool.")
        print(f"[TEXT] {text}")
        return False

    try:
        if method == "xdotool":
            print(f"[TYPE] Typing {len(text)} chars via xdotool")
            subprocess.run(
                ["xdotool", "type", "--clearmodifiers", "--", text],
                check=True, timeout=10
            )
        elif method == "ydotool":
            # ydotool type only maps ASCII (US-QWERTY) keycodes and silently
            # drops non-ASCII characters (e.g. Cyrillic). Use clipboard paste
            # automatically for any non-ASCII text.
            if not text.isascii():
                print(f"[TYPE] Non-ASCII text ({len(text)} chars), using clipboard paste")
                return _type_via_clipboard(text)
            print(f"[TYPE] Typing {len(text)} chars via ydotool")
            subprocess.run(
                ["ydotool", "type", "--", text],
                check=True, timeout=10
            )
        elif method == "wtype":
            print(f"[TYPE] Typing {len(text)} chars via wtype")
            subprocess.run(
                ["wtype", "--", text],
                check=True, timeout=10
            )
        print("[TYPE] Text injected successfully")
        return True

    except (subprocess.CalledProcessError, subprocess.TimeoutExpired, FileNotFoundError) as e:
        print(f"[WARN] {method} failed: {e}")
        # Fall back to clipboard paste
        print("[INFO] Trying clipboard fallback...")
        return _type_via_clipboard(text)

def _type_via_clipboard(text):
    """Type text by copying to clipboard and simulating paste."""
    session_type = os.environ.get("XDG_SESSION_TYPE", "").lower()
    try:
        if session_type == "wayland":
            subprocess.run(["wl-copy", "--", text], check=True, timeout=5)
            # ydotool key: Ctrl(29) down, V(47) down, V up, Ctrl up
            subprocess.run(
                ["ydotool", "key", "29:1", "47:1", "47:0", "29:0"],
                check=True, timeout=5
            )
        else:
            subprocess.run(
                ["xclip", "-selection", "clipboard"],
                input=text.encode(), check=True, timeout=5
            )
            subprocess.run(
                ["xdotool", "key", "--clearmodifiers", "ctrl+v"],
                check=True, timeout=5
            )
        return True

    except (subprocess.CalledProcessError, subprocess.TimeoutExpired, FileNotFoundError) as e:
        print(f"[ERROR] Clipboard fallback also failed: {e}")
        print(f"[TEXT] {text}")
        return False

# ============ Sound Feedback ============

def play_sound(sound_type):
    """Play feedback sound (start/stop recording)."""
    if not config.get("sound_feedback", True):
        return
    try:
        if sound_type == "start":
            subprocess.run(
                ["paplay", "/usr/share/sounds/freedesktop/stereo/message.oga"],
                capture_output=True, timeout=1
            )
        elif sound_type == "stop":
            subprocess.run(
                ["paplay", "/usr/share/sounds/freedesktop/stereo/complete.oga"],
                capture_output=True, timeout=1
            )
    except (subprocess.TimeoutExpired, FileNotFoundError):
        pass

# ============ Desktop Notifications ============

def notify(summary, body="", urgency="normal"):
    """Send a desktop notification via notify-send (fire-and-forget).

    Falls back to print() if notify-send isn't available.
    urgency: 'low', 'normal', or 'critical'
    """
    try:
        cmd = [
            "notify-send",
            "--app-name=Whisper Dictate",
            f"--urgency={urgency}",
            summary,
        ]
        if body:
            cmd.append(body)
        subprocess.Popen(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    except FileNotFoundError:
        print(f"[NOTIFY] {summary}" + (f" - {body}" if body else ""))

# ============ Visual Overlay ============

class OverlayClient:
    """Manages the floating GTK3 pill overlay subprocess (overlay.py).

    Runs overlay.py with system python3 (which has PyGObject/GTK3) so it
    doesn't require GUI packages inside the venv and never blocks audio threads.
    """

    def __init__(self, enabled=True, position="bottom"):
        self.enabled = enabled
        self.position = position
        self._proc = None
        self._lock = threading.Lock()
        if self.enabled:
            self._start()

    def _find_python(self):
        # Prefer system python3 which has gi (PyGObject) + cairo
        for candidate in ("/usr/bin/python3", shutil.which("python3"), sys.executable):
            if candidate and os.path.exists(candidate):
                return candidate
        return sys.executable

    def _start(self):
        script = Path(__file__).parent / "overlay.py"
        if not script.exists():
            self.enabled = False
            return
        env = os.environ.copy()
        env.setdefault("GDK_BACKEND", "x11")
        try:
            self._proc = subprocess.Popen(
                [self._find_python(), str(script), "--position", self.position],
                stdin=subprocess.PIPE,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.PIPE,
                env=env,
                text=True,
                bufsize=1,
            )
            print(f"[INIT] Visual overlay started ({self.position})")
        except Exception as e:
            print(f"[WARN] Could not start visual overlay: {e}")
            self._proc = None
            self.enabled = False

    def set_state(self, state, text=None, value=None):
        if not self.enabled:
            return
        payload = {"state": state}
        if text is not None:
            payload["text"] = text
        if value is not None:
            payload["value"] = value
        line = json.dumps(payload) + "\n"
        with self._lock:
            if self._proc is None or self._proc.poll() is not None:
                return
            try:
                self._proc.stdin.write(line)
                self._proc.stdin.flush()
            except (BrokenPipeError, OSError):
                self._proc = None

    def set_enabled(self, enabled):
        self.enabled = bool(enabled)
        if self.enabled and (self._proc is None or self._proc.poll() is not None):
            self._start()
        elif not self.enabled:
            self.stop()

    def stop(self):
        with self._lock:
            if self._proc is not None:
                try:
                    self._proc.stdin.close()
                    self._proc.terminate()
                    self._proc.wait(timeout=2)
                except Exception:
                    pass
                self._proc = None

# ============ KDE System Tray ============

class TrayClient:
    """Manages the KDE StatusNotifierItem tray subprocess (tray.py)."""

    def __init__(self, on_action=None):
        self._on_action = on_action
        self._proc = None
        self._lock = threading.Lock()
        self._state = {
            "state": "loading",
            "enabled": True,
            "hotkey": config.get("hotkey", "ctrl+space"),
            "model": config.get("model", ""),
            "overlay": config.get("overlay", True),
            "sound": config.get("sound_feedback", True),
        }
        self._start()

    def _find_python(self):
        for candidate in ("/usr/bin/python3", shutil.which("python3"), sys.executable):
            if candidate and os.path.exists(candidate):
                return candidate
        return sys.executable

    def _start(self):
        script = Path(__file__).parent / "tray.py"
        if not script.exists():
            return
        try:
            self._proc = subprocess.Popen(
                [self._find_python(), str(script)],
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                bufsize=1,
            )
            threading.Thread(target=self._read_actions, daemon=True, name="TrayReader").start()
            self._send(self._state)
            print("[INIT] KDE tray icon started")
        except Exception as e:
            print(f"[WARN] Could not start tray icon: {e}")
            self._proc = None

    def _read_actions(self):
        proc = self._proc
        if proc is None or proc.stdout is None:
            return
        try:
            for line in proc.stdout:
                line = line.strip()
                if not line:
                    continue
                try:
                    msg = json.loads(line)
                    action = msg.get("action")
                    if action and self._on_action:
                        self._on_action(action)
                except json.JSONDecodeError:
                    continue
        except Exception:
            pass

    def _send(self, payload):
        line = json.dumps(payload) + "\n"
        with self._lock:
            if self._proc is None or self._proc.poll() is not None:
                return
            try:
                self._proc.stdin.write(line)
                self._proc.stdin.flush()
            except (BrokenPipeError, OSError):
                self._proc = None

    def update(self, **kwargs):
        self._state.update(kwargs)
        self._send(self._state)

    def stop(self):
        with self._lock:
            if self._proc is not None:
                try:
                    self._proc.stdin.close()
                    self._proc.terminate()
                    self._proc.wait(timeout=2)
                except Exception:
                    pass
                self._proc = None

# ============ Audio Health Monitor ============

class AudioHealthMonitor:
    """Background monitor that checks for working audio input devices.

    Sends desktop notifications on state transitions (mic connected/disconnected).
    """

    # Device name substrings that indicate virtual/loopback devices
    _VIRTUAL_NAMES = {"null", "dummy", "loopback"}

    def __init__(self, check_interval=30):
        self.check_interval = check_interval
        self._mic_available = None  # None = unknown (first check)
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._run, daemon=True, name="AudioHealthMonitor")

    def start(self):
        self._thread.start()

    def stop(self):
        self._stop.set()

    def _is_real_device(self, name):
        """Check if a device name looks like a real hardware device."""
        name_lower = name.lower()
        return not any(virt in name_lower for virt in self._VIRTUAL_NAMES)

    def _check_mic(self):
        """Check if any real audio input device is available."""
        try:
            import pyaudio
            pa = pyaudio.PyAudio()
            try:
                for i in range(pa.get_device_count()):
                    try:
                        info = pa.get_device_info_by_index(i)
                        if info.get("maxInputChannels", 0) > 0 and self._is_real_device(info.get("name", "")):
                            return True
                    except Exception:
                        continue
                return False
            finally:
                pa.terminate()
        except Exception as e:
            print(f"[WARN] Audio health check failed: {e}")
            return None  # unknown, don't change state

    def _run(self):
        """Background loop: check mic availability and notify on changes."""
        while not self._stop.is_set():
            available = self._check_mic()

            if available is None:
                # Check failed, skip this cycle
                pass
            elif self._mic_available is None:
                # First check — normal urgency so the user can dismiss it
                if not available:
                    notify(
                        "No Microphone Detected",
                        "Connect a microphone to use voice dictation.",
                    )
                    print("[WARN] No audio input device detected")
                self._mic_available = available
            elif available != self._mic_available:
                # State transition
                if available:
                    notify("Microphone Connected", "Voice dictation is ready.")
                    print("[INFO] Microphone connected")
                else:
                    notify(
                        "Microphone Disconnected",
                        "Voice dictation needs a microphone to work.",
                        urgency="critical",
                    )
                    print("[WARN] Microphone disconnected")
                self._mic_available = available

            self._stop.wait(self.check_interval)

# ============ Main Recorder ============

class WhisperDictation:
    def __init__(self, overlay=None, tray=None):
        self.overlay = overlay
        self.tray = tray
        self.recorder = None
        self.enabled = True
        self.is_recording = False
        self.is_processing = False
        self.lock = threading.Lock()
        self._processing_deadline = 0  # auto-reset safety net

        print(f"[INIT] Loading Whisper model: {config['model']}")
        print(f"[INIT] This may take a moment on first run...")

        # Prevent PipeWire/PulseAudio from ducking (lowering) other audio
        # when the microphone capture stream is opened. Without this, opening
        # a recording stream classified as "phone" or "communication" triggers
        # automatic volume reduction of music/video playback.
        os.environ.setdefault("PULSE_PROP_media.role", "music")

        # When using CUDA, ensure pip-installed nvidia-cublas-cu12 libs are
        # discoverable by both the current process (ctypes) and any spawned
        # RealtimeSTT worker processes (LD_LIBRARY_PATH).
        if config["device"] == "cuda":
            for p in sys.path:
                cublas_dir = Path(p) / "nvidia" / "cublas" / "lib"
                if cublas_dir.is_dir():
                    cur = os.environ.get("LD_LIBRARY_PATH", "")
                    if str(cublas_dir) not in cur.split(":"):
                        os.environ["LD_LIBRARY_PATH"] = (
                            f"{cublas_dir}:{cur}" if cur else str(cublas_dir)
                        )
                    for lib in sorted(cublas_dir.glob("libcublas*.so.12")):
                        try:
                            ctypes.CDLL(str(lib), mode=ctypes.RTLD_GLOBAL)
                        except OSError:
                            pass
                    break

        from RealtimeSTT import AudioToTextRecorder

        self._custom_audio_thread = None
        device_idx = config.get("input_device_index")
        use_custom_capture = device_idx is not None

        recorder_kwargs = dict(
            model=config["model"],
            language=config["language"],
            device=config["device"],
            compute_type=config["compute_type"],
            spinner=False,
            no_log_file=True,
            sample_rate=16000,
            silero_sensitivity=config.get("silero_sensitivity", 0.4),
            silero_deactivity_detection=config.get("silero_deactivity_detection", True),
            webrtc_sensitivity=config.get("webrtc_sensitivity", 3),
            post_speech_silence_duration=config.get("post_speech_silence_duration", 0.6),
            min_length_of_recording=0.5,
            min_gap_between_recordings=0,
            enable_realtime_transcription=False,
            on_recording_start=self._on_recording_start,
            on_recording_stop=self._on_recording_stop,
            on_vad_start=lambda: print("[VAD] Speech detected"),
            on_vad_stop=lambda: print("[VAD] Silence detected"),
        )
        print(
            f"[INIT] Config: model={config['model']} lang={config['language']} "
            f"device={config['device']}({config['compute_type']}) "
            f"silero={recorder_kwargs['silero_sensitivity']} "
            f"silero_deact={recorder_kwargs['silero_deactivity_detection']} "
            f"webrtc={recorder_kwargs['webrtc_sensitivity']} "
            f"silence={recorder_kwargs['post_speech_silence_duration']}s"
        )
        print(f"[INIT] Log file: {LOG_PATH}")
        if use_custom_capture:
            recorder_kwargs["use_microphone"] = False
            print(f"[INIT] Using direct audio capture from device index: {device_idx}")
        self.recorder = AudioToTextRecorder(**recorder_kwargs)
        if not use_custom_capture:
            # Keep microphone muted between hotkey presses so RealtimeSTT
            # does not auto-trigger VAD/recording in the background.
            self.recorder.set_microphone(False)

        if use_custom_capture:
            self._start_custom_audio_capture(device_idx)

        print(f"[READY] Model loaded. Press {config['hotkey']} to start dictating.")

        # Background watchdog to auto-reset stuck state
        self._watchdog = threading.Thread(target=self._watchdog_loop, daemon=True)
        self._watchdog.start()

    def _start_custom_audio_capture(self, device_index):
        """Start a background thread that captures audio directly from an ALSA
        device (bypassing PipeWire's broken S32->S16 conversion) and feeds it
        to the RealtimeSTT recorder."""
        import pyaudio
        import numpy as np

        pa = pyaudio.PyAudio()
        info = pa.get_device_info_by_index(device_index)
        native_rate = int(info["defaultSampleRate"])
        channels = min(int(info["maxInputChannels"]), 2)

        # Try 32-bit first (needed for devices like Volt 2 that use 24-bit-in-32-bit),
        # fall back to 16-bit
        try:
            stream = pa.open(
                format=pyaudio.paInt32, channels=channels, rate=native_rate,
                input=True, input_device_index=device_index, frames_per_buffer=1024,
            )
            sample_width = 4
            dtype = np.int32
            print(f"[INIT] Audio capture: {info['name']} @ {native_rate}Hz/{channels}ch/32bit")
        except Exception:
            stream = pa.open(
                format=pyaudio.paInt16, channels=channels, rate=native_rate,
                input=True, input_device_index=device_index, frames_per_buffer=1024,
            )
            sample_width = 2
            dtype = np.int16
            print(f"[INIT] Audio capture: {info['name']} @ {native_rate}Hz/{channels}ch/16bit")

        gain = float(config.get("input_gain", 1.0))
        if gain != 1.0:
            print(f"[INIT] Software input gain: {gain}x")

        def capture_loop():
            while True:
                try:
                    data = stream.read(1024, exception_on_overflow=False)
                    samples = np.frombuffer(data, dtype=dtype)
                    if channels == 2:
                        samples = samples.reshape(-1, 2)[:, 0]
                    if dtype == np.int32:
                        samples = (samples >> 16).astype(np.int16)
                    if gain != 1.0:
                        amplified = samples.astype(np.int32) * gain
                        samples = np.clip(amplified, -32768, 32767).astype(np.int16)
                    if self.is_recording:
                        self.recorder.feed_audio(samples, original_sample_rate=native_rate)
                except Exception as e:
                    print(f"[WARN] Audio capture error: {e}")
                    time.sleep(0.1)

        self._custom_audio_thread = threading.Thread(target=capture_loop, daemon=True)
        self._custom_audio_thread.start()

    def _sync_tray_idle(self):
        if self.tray:
            self.tray.update(
                state="idle" if self.enabled else "paused",
                enabled=self.enabled,
            )

    def set_enabled(self, enabled):
        with self.lock:
            self.enabled = bool(enabled)
            was_recording = self.is_recording
            if not self.enabled and was_recording:
                self.is_recording = False
                threading.Thread(target=self.recorder.abort, daemon=True).start()
                if self.overlay:
                    self.overlay.set_state("hidden")
        print(f"[STATE] Dictation {'activated' if self.enabled else 'paused'}")
        self._sync_tray_idle()

    def toggle_enabled(self):
        self.set_enabled(not self.enabled)

    def shutdown(self):
        """Cleanly stop RealtimeSTT recorder and any multiprocessing children."""
        import multiprocessing

        if self.recorder is not None:
            t = threading.Thread(target=self._safe_recorder_shutdown, daemon=True)
            t.start()
            t.join(timeout=2.0)

        for child in multiprocessing.active_children():
            try:
                child.terminate()
            except Exception:
                pass
        for child in multiprocessing.active_children():
            try:
                child.join(timeout=0.5)
                if child.is_alive():
                    child.kill()
            except Exception:
                pass

    def _safe_recorder_shutdown(self):
        try:
            self.recorder.shutdown()
        except Exception:
            pass

    def _drop_unrequested_recording(self):
        """RealtimeSTT 1.x re-arms VAD after every text() (continuous_listening), so after
        a session it may be recording on its own; drop that audio so it neither shows as
        "recording" nor leaks into the next dictation. Call with self.lock held."""
        r = self.recorder
        r.continuous_listening = False
        r.start_recording_on_voice_activity = False
        if r.is_recording:
            r.recording_start_time = 0  # bypass stop()'s min_length_of_recording guard
            r.stop()
        while r.has_pending_recordings():
            r.recorded_audio_queue.get_nowait()

    def _on_recording_start(self):
        if not (self.is_recording and self.is_processing):
            print("[REC] Ignoring recording RealtimeSTT started on its own")
            return
        print("[REC] Recording...")
        if self.overlay:
            self.overlay.set_state("recording")
        if self.tray:
            self.tray.update(state="recording", enabled=self.enabled)

    def _on_recording_stop(self):
        # NOTE: do not touch self.is_recording here. This callback fires after
        # EVERY utterance/segment (including force-cut ones); the session-level
        # flag is owned by the record() loop so it can continue listening.
        if not self.is_processing:
            return  # recording outside a session (see _drop_unrequested_recording)
        print("[REC] Processing...")
        if self.overlay:
            self.overlay.set_state("processing")
        if self.tray:
            self.tray.update(state="processing", enabled=self.enabled)

    def _process_text(self, text, session_active=False):
        """Called when transcription is complete."""
        try:
            if text and text.strip():
                print(f"[TEXT] {text}")
                type_text(text + " ")
                if self.overlay:
                    self.overlay.set_state("done" if not session_active else "recording", text=text.strip())
            else:
                if self.overlay:
                    self.overlay.set_state("hidden" if not session_active else "recording")
        finally:
            if not session_active:
                # Only reset state when the whole session ends; otherwise the
                # watchdog must keep running to cut further segments.
                with self.lock:
                    self.is_processing = False
                self._sync_tray_idle()

    def _is_stuck(self):
        """Check if processing has been stuck too long (safety net)."""
        if self.is_processing and self._processing_deadline > 0:
            if time.time() > self._processing_deadline:
                self._cut_segment("max_segment_seconds")
                return True
        return False

    def _cut_segment(self, reason):
        """Claude-style segment cut: force-stop the current recording so the
        session loop picks up the cut audio for transcription, while RealtimeSTT
        immediately resumes VAD listening into a fresh buffer."""
        max_seg = float(config.get("max_segment_seconds", 30))
        try:
            if getattr(self.recorder, "is_recording", False):
                print(f"[REC] Segment limit reached ({reason}), cutting & transcribing...")
                threading.Thread(target=self.recorder.stop, daemon=True).start()
            else:
                print(f"[REC] No speech in segment ({reason}), restarting listener...")
                threading.Thread(target=self.recorder.abort, daemon=True).start()
        except Exception as e:
            print(f"[WARN] Segment cut failed: {e}")
        # Arm the next segment window while the session stays active
        self._processing_deadline = time.time() + max_seg

    def _watchdog_loop(self):
        """Background loop that cuts long utterances into segments and
        auto-resets stuck state without waiting for a keypress."""
        while True:
            time.sleep(1)
            with self.lock:
                self._is_stuck()

    def toggle_recording(self):
        """Toggle recording on/off."""
        with self.lock:
            if not self.enabled:
                return
            self._is_stuck()

            if self.is_recording:
                if getattr(self.recorder, "is_recording", False):
                    print("[REC] Stopping recording manually...")
                    self.is_recording = False
                    threading.Thread(target=self.recorder.stop, daemon=True).start()
                else:
                    print("[REC] Cancelling recording (no speech detected yet)...")
                    self.is_recording = False
                    threading.Thread(target=self.recorder.abort, daemon=True).start()
                    self._sync_tray_idle()
                return

            if self.is_processing:
                print("[BUSY] Still processing previous recording...")
                return

            self.is_recording = True
            self.is_processing = True
            self._processing_deadline = time.time() + float(config.get("max_segment_seconds", 30))

            play_sound("start")
            if self.overlay:
                self.overlay.set_state("recording")
            if self.tray:
                self.tray.update(state="recording", enabled=self.enabled)

            def record():
                """Main session loop: each iteration waits for one utterance
                (or a force-cut segment) and transcribes it. After a result the
                loop continues only if the user is still talking (Claude-style);
                otherwise the session ends and the microphone is turned off."""
                try:
                    self.recorder.clear_audio_queue()
                    if config.get("input_device_index") is None:
                        self.recorder.set_microphone(True)
                    segment_idx = 0
                    while True:
                        t0 = time.time()
                        print("[REC] Waiting for speech...")
                        text = self.recorder.text()
                        elapsed = time.time() - t0
                        if text and text.strip():
                            print(f"[REC] Transcribed in {elapsed:.2f}s")
                        else:
                            print(f"[REC] Empty result after {elapsed:.2f}s")
                        # A non-empty result means the user was speaking; after a
                        # force-cut (30s) RealtimeSTT keeps listening, so more
                        # speech may already be buffered -> continue the session.
                        # self.is_recording: after a manual stop RealtimeSTT may already be
                        # recording again on its own; that is not the user still talking.
                        still_talking = (self.is_recording and bool(text and text.strip())
                                         and getattr(self.recorder, "is_recording", False))
                        self._process_text(text, session_active=still_talking)
                        if not self.is_recording or not still_talking:
                            break
                        segment_idx += 1
                        print(f"[REC] Continuing session (segment {segment_idx + 1})...")
                        # Arm the next segment window
                        with self.lock:
                            self._processing_deadline = time.time() + float(config.get("max_segment_seconds", 30))
                except Exception as e:
                    print(f"[ERROR] Recording failed: {e}")
                    if self.overlay:
                        self.overlay.set_state("error", text="Recording failed")
                    with self.lock:
                        self.is_processing = False
                    self._sync_tray_idle()
                finally:
                    if config.get("input_device_index") is None:
                        self.recorder.set_microphone(False)
                    print("[REC] Session ended, microphone off")
                    with self.lock:  # held so a new session can't start mid-reset
                        self.is_recording = False
                        self.is_processing = False
                        self._processing_deadline = 0
                        self._drop_unrequested_recording()
                    play_sound("stop")

            threading.Thread(target=record, daemon=True).start()

# ============ Hotkey Listener (evdev) ============

def _init_evdev():
    """Import and validate evdev availability."""
    try:
        import evdev
        from evdev import ecodes
        return evdev, ecodes
    except ImportError:
        print("[ERROR] python-evdev is required but not installed.")
        print("        Install with: pip install evdev")
        sys.exit(1)

# Modifier key name -> evdev keycodes (left/right variants)
_MODIFIER_NAMES = {
    'ctrl':    'KEY_LEFTCTRL KEY_RIGHTCTRL',
    '<ctrl>':  'KEY_LEFTCTRL KEY_RIGHTCTRL',
    'lctrl':   'KEY_LEFTCTRL',
    'rctrl':   'KEY_RIGHTCTRL',
    'alt':     'KEY_LEFTALT KEY_RIGHTALT',
    '<alt>':   'KEY_LEFTALT KEY_RIGHTALT',
    'lalt':    'KEY_LEFTALT',
    'ralt':    'KEY_RIGHTALT',
    'shift':   'KEY_LEFTSHIFT KEY_RIGHTSHIFT',
    '<shift>': 'KEY_LEFTSHIFT KEY_RIGHTSHIFT',
    'super':   'KEY_LEFTMETA KEY_RIGHTMETA',
    '<super>': 'KEY_LEFTMETA KEY_RIGHTMETA',
    'cmd':     'KEY_LEFTMETA KEY_RIGHTMETA',
    '<cmd>':   'KEY_LEFTMETA KEY_RIGHTMETA',
}

# Non-modifier key names -> evdev keycode name
_KEY_NAMES = {
    'space': 'KEY_SPACE', 'enter': 'KEY_ENTER', 'tab': 'KEY_TAB',
    'esc': 'KEY_ESC', 'backspace': 'KEY_BACKSPACE', 'delete': 'KEY_DELETE',
    'up': 'KEY_UP', 'down': 'KEY_DOWN', 'left': 'KEY_LEFT', 'right': 'KEY_RIGHT',
    'home': 'KEY_HOME', 'end': 'KEY_END', 'pageup': 'KEY_PAGEUP', 'pagedown': 'KEY_PAGEDOWN',
    'insert': 'KEY_INSERT', 'pause': 'KEY_PAUSE', 'capslock': 'KEY_CAPSLOCK',
    **{f'f{i}': f'KEY_F{i}' for i in range(1, 13)},
}

def parse_hotkey_evdev(hotkey_str, ecodes):
    """Parse hotkey string into (modifier_sets, trigger_keycode).

    modifier_sets: list of frozensets, each containing equivalent keycodes
                   (e.g., frozenset({KEY_LEFTCTRL, KEY_RIGHTCTRL}))
    trigger_keycode: int keycode for the non-modifier key
    """
    parts = hotkey_str.lower().split('+')
    modifiers = []
    trigger = None

    for part in parts:
        part = part.strip()
        if part in _MODIFIER_NAMES:
            codes = frozenset(
                getattr(ecodes, name)
                for name in _MODIFIER_NAMES[part].split()
            )
            modifiers.append(codes)
        elif part in _KEY_NAMES:
            trigger = getattr(ecodes, _KEY_NAMES[part])
        elif len(part) == 1 and part.isalpha():
            trigger = getattr(ecodes, f'KEY_{part.upper()}', None)
        elif len(part) == 1 and part.isdigit():
            trigger = getattr(ecodes, f'KEY_{part}', None)

    # Support modifier-only hotkeys (e.g., just "alt")
    # Convert the modifier keycodes into trigger keycodes with no modifiers required
    if trigger is None and len(modifiers) == 1:
        trigger = modifiers[0]  # frozenset of equivalent keycodes (e.g., LEFT_ALT, RIGHT_ALT)
        modifiers = []

    return modifiers, trigger

def find_keyboard_devices(evdev, ecodes):
    """Find all physical keyboard input devices (excluding ydotool virtual device)."""
    devices = []
    permission_denied = 0
    for path in evdev.list_devices():
        try:
            dev = evdev.InputDevice(path)
            if "ydotool" in (dev.name or "").lower():
                dev.close()
                continue
            caps = dev.capabilities()
            if ecodes.EV_KEY in caps:
                keys = caps[ecodes.EV_KEY]
                # Accept devices with letter keys (standard keyboards)
                # or devices with the specific hotkey trigger key
                if ecodes.KEY_A in keys and ecodes.KEY_Z in keys:
                    devices.append(dev)
        except PermissionError:
            permission_denied += 1
        except OSError:
            continue
    return devices, permission_denied

def run_hotkey_listener(hotkey_str, callback, stop_event=None):
    """Block forever, listening for the hotkey combo and calling callback."""
    evdev, ecodes = _init_evdev()
    modifiers, trigger = parse_hotkey_evdev(hotkey_str, ecodes)

    if trigger is None:
        print(f"[ERROR] Could not parse hotkey trigger key from: {hotkey_str}")
        sys.exit(1)

    # Normalize trigger to a frozenset of keycodes for uniform handling
    if isinstance(trigger, int):
        trigger_keys = frozenset({trigger})
    else:
        trigger_keys = trigger  # already a frozenset from modifier-only hotkey

    keyboards, permission_denied = find_keyboard_devices(evdev, ecodes)
    if not keyboards:
        total_devices = len(list(Path("/dev/input/").glob("event*")))
        accessible = total_devices - permission_denied
        print("[ERROR] No keyboard devices found!")
        if permission_denied > 0:
            in_group = os.popen("id -nG").read().split()
            print(f"        {permission_denied} of {total_devices} input devices are inaccessible (permission denied).")
            if "input" not in in_group:
                print(f"        Your current session groups: {' '.join(in_group)}")
                print(f"        The 'input' group is NOT active in this session.")
                # Check if user is in the group in /etc/group but session hasn't picked it up
                import grp
                try:
                    input_members = grp.getgrnam("input").gr_mem
                    username = os.environ.get("USER", "")
                    if username in input_members:
                        print(f"        NOTE: '{username}' IS in the 'input' group in /etc/group,")
                        print(f"        but your desktop session hasn't picked it up yet.")
                        print(f"        You must FULLY LOG OUT of your desktop session and log back in.")
                        print(f"        (Closing a terminal or rebooting a service is not enough.)")
                    else:
                        print("        Add yourself to the 'input' group:")
                        print("          sudo usermod -aG input $USER")
                        print("        Then log out of your desktop session and log back in.")
                except KeyError:
                    print("        Add yourself to the 'input' group:")
                    print("          sudo usermod -aG input $USER")
                    print("        Then log out of your desktop session and log back in.")
            else:
                print("        You are in the 'input' group but no keyboard was detected.")
                print("        Your keyboard may not expose standard key capabilities.")
        else:
            print("        Make sure you're in the 'input' group:")
            print("          sudo usermod -aG input $USER")
            print("        Then log out and back in.")
        sys.exit(1)

    dev_names = ', '.join(d.name for d in keyboards)
    print(f"[INIT] Listening on: {dev_names}")

    pressed_keys = set()
    last_trigger = 0
    # list_devices() only returns nodes we can open, so a device whose permissions
    # udev fixes after hotplug shows up as a new path and gets picked up then.
    known_paths = set(evdev.list_devices())
    last_check = time.time()

    def devices_changed():
        """True if an input device was added/removed or a keyboard node was replaced."""
        if set(evdev.list_devices()) != known_paths:
            return True
        for dev in keyboards:
            try:
                if os.stat(dev.path).st_ino != os.fstat(dev.fd).st_ino:
                    return True
            except OSError:
                return True
        return False

    def rescan():
        """Reopen keyboards: start listening to new ones, drop removed ones."""
        nonlocal keyboards, known_paths
        for dev in keyboards:
            try: dev.close()
            except Exception: pass
        known_paths = set(evdev.list_devices())
        keyboards, _ = find_keyboard_devices(evdev, ecodes)
        pressed_keys.clear()
        if keyboards:
            print(f"[INIT] Re-listening on: {', '.join(d.name for d in keyboards)}")
        else:
            print("[WARN] No keyboards connected, waiting for one...")

    while not (stop_event and stop_event.is_set()):
        try:
            if time.time() - last_check >= 30:  # poll for hotplug even while keys are being typed
                last_check = time.time()
                if devices_changed():
                    rescan()
            r, _, _ = select.select(keyboards, [], [], 0.5)
            for dev in r:
                try:
                    for event in dev.read():
                        if event.type != ecodes.EV_KEY:
                            continue
                        if event.value == 1:       # key down
                            pressed_keys.add(event.code)
                        elif event.value == 0:     # key up
                            pressed_keys.discard(event.code)

                        # Trigger on key-down of the trigger key
                        if event.code in trigger_keys and event.value == 1:
                            all_mods = all(
                                any(k in pressed_keys for k in mod_set)
                                for mod_set in modifiers
                            )
                            if all_mods:
                                now = time.time()
                                if now - last_trigger > 0.3:  # debounce
                                    last_trigger = now
                                    print(f"[HOTKEY] Triggered ({hotkey_str})")
                                    callback()
                except (OSError, IOError):
                    # Device disconnected, refresh list (rest of `r` may be closed now)
                    time.sleep(0.5)
                    rescan()
                    break
        except (OSError, IOError, ValueError):
            time.sleep(1)
            rescan()

# ============ Single-Instance Lock ============

def _acquire_single_instance_lock():
    """Prevent running multiple instances simultaneously."""
    runtime_dir = os.environ.get("XDG_RUNTIME_DIR") or "/tmp"
    lock_path = Path(runtime_dir) / "linux-whisper.lock"
    lock_file = open(lock_path, "w")
    try:
        fcntl.flock(lock_file.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        lock_file.write(str(os.getpid()))
        lock_file.flush()
        return lock_file
    except BlockingIOError:
        lock_file.close()
        return None

# ============ Main ============

def main():
    lock_file = _acquire_single_instance_lock()
    if lock_file is None:
        print("[INFO] Whisper Dictation is already running.")
        notify("Whisper Dictation", "Already running in the system tray.")
        sys.exit(0)

    save_default_config()

    stop_event = threading.Event()
    dictation_ref = [None]
    overlay = None
    tray = None

    def handle_tray_action(action):
        d = dictation_ref[0]
        if action == "toggle_enabled" and d is not None:
            d.toggle_enabled()
        elif action == "toggle_recording" and d is not None:
            d.toggle_recording()
        elif action == "toggle_overlay" and overlay is not None:
            new_val = not overlay.enabled
            config["overlay"] = new_val
            overlay.set_enabled(new_val)
            if tray is not None:
                tray.update(overlay=new_val)
        elif action == "toggle_sound":
            new_val = not config.get("sound_feedback", True)
            config["sound_feedback"] = new_val
            if tray is not None:
                tray.update(sound=new_val)
        elif action == "open_config":
            subprocess.Popen(
                ["xdg-open", str(CONFIG_PATH)],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
        elif action == "quit":
            print("\n[EXIT] Quit requested from tray.")
            stop_event.set()

    signal.signal(signal.SIGTERM, lambda *_: stop_event.set())
    signal.signal(signal.SIGINT, lambda *_: stop_event.set())

    # Show tray icon immediately in "loading" state
    tray = TrayClient(on_action=handle_tray_action)

    # Start audio health monitor early (before model load)
    audio_monitor = AudioHealthMonitor()
    audio_monitor.start()

    # Check for input method
    method = detect_input_method()
    if not method:
        print("[WARN] No input method found!")
        if shutil.which("pacman"):
            print("       Install ydotool: sudo pacman -S ydotool")
        else:
            print("       Install ydotool: sudo apt install ydotool")
        print("       Then run: ./install.sh  (to set up permissions)")
        print("       Text will be printed to console instead.")
        notify(
            "No Input Method Found",
            "Install ydotool to enable typing. Text will be printed to console.",
            urgency="critical",
        )
    else:
        print(f"[INIT] Using input method: {method}")

    overlay = OverlayClient(
        enabled=config.get("overlay", True),
        position=config.get("overlay_position", "bottom"),
    )

    dictation = WhisperDictation(overlay=overlay, tray=tray)
    dictation_ref[0] = dictation
    tray.update(state="idle", enabled=True)

    print(f"\n{'='*50}")
    print(f"  Linux Whisper Dictation")
    print(f"  Hotkey: {config['hotkey']}")
    print(f"  Model: {config['model']}")
    print(f"{'='*50}")
    print(f"\nPress {config['hotkey']} to start dictating.")
    print("Press Ctrl+C or use the tray menu to exit.\n")

    notify("Whisper Dictate Ready", f"Press {config['hotkey']} to dictate.")

    try:
        run_hotkey_listener(config["hotkey"], dictation.toggle_recording, stop_event=stop_event)
    except KeyboardInterrupt:
        pass
    finally:
        if dictation_ref[0] is not None:
            dictation_ref[0].shutdown()
        audio_monitor.stop()
        overlay.stop()
        tray.stop()
        try:
            lock_file.close()
        except Exception:
            pass
        print("\n[EXIT] Goodbye!", flush=True)
        os._exit(0)

if __name__ == "__main__":
    main()
