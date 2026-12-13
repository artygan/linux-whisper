#!/bin/bash
# Linux Whisper Dictation - Install & Setup Script

set -e

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
cd "$SCRIPT_DIR"

echo "========================================"
echo "  Linux Whisper Dictation - Installer"
echo "========================================"
echo ""

# ---- Detect distribution / package manager ----
PKG_MGR=""
if [ -r /etc/os-release ]; then
    . /etc/os-release
    DISTRO_IDS=" ${ID:-} ${ID_LIKE:-} "
    case "$DISTRO_IDS" in
        *" arch "*|*" cachyos "*|*" manjaro "*|*" endeavouros "*) PKG_MGR="pacman" ;;
        *" debian "*|*" ubuntu "*)                                PKG_MGR="apt" ;;
    esac
fi
# Fall back to whichever package manager is present
if [ -z "$PKG_MGR" ]; then
    if command -v pacman &> /dev/null; then PKG_MGR="pacman"
    elif command -v apt &> /dev/null; then PKG_MGR="apt"
    fi
fi
echo "[OK] Package manager: ${PKG_MGR:-unknown}"

# ---- Check Python ----
# Override with e.g. PYTHON=python3.13 ./install.sh if the system Python is too new for some wheel
PYTHON="${PYTHON:-python3}"
if ! command -v "$PYTHON" &> /dev/null; then
    if [ "$PKG_MGR" = "pacman" ]; then
        echo "[ERROR] Python is required: sudo pacman -S python"
    else
        echo "[ERROR] Python3 is required but not installed."
    fi
    exit 1
fi
echo "[OK] Python found: $($PYTHON --version)"

# ---- Check/install system dependencies ----
MISSING_PKGS=()

# pkg_installed <package>: is this package installed via the native package manager?
pkg_installed() {
    case "$PKG_MGR" in
        pacman) pacman -Qq "$1" &> /dev/null ;;
        apt)    dpkg -s "$1" &> /dev/null ;;
        *)      return 1 ;;
    esac
}

# need_pkg <command-or-empty> <package>: queue <package> if the command is missing
# (or, when no command is given, if the package itself is not installed).
need_pkg() {
    local cmd="$1" pkg="$2"
    if [ -n "$cmd" ]; then
        command -v "$cmd" &> /dev/null && return 0
    else
        pkg_installed "$pkg" && return 0
    fi
    MISSING_PKGS+=("$pkg")
}

case "$PKG_MGR" in
    pacman)
        need_pkg ydotool ydotool
        need_pkg ffmpeg ffmpeg
        need_pkg ""      portaudio                    # headers + lib (PyAudio builds against it)
        need_pkg paplay  libpulse                     # sound feedback (works with pipewire-pulse)
        need_pkg notify-send libnotify                # desktop notifications
        need_pkg ""      sound-theme-freedesktop      # start/stop sound files
        # PyAudio has no prebuilt Linux wheel, it is compiled during pip install
        if ! command -v gcc &> /dev/null || ! command -v make &> /dev/null; then
            MISSING_PKGS+=(base-devel)
        fi
        if [ "$XDG_SESSION_TYPE" = "wayland" ]; then
            need_pkg wl-copy wl-clipboard
        else
            need_pkg xdotool xdotool
            need_pkg xclip xclip
        fi
        ;;
    apt)
        need_pkg ydotool ydotool
        if [ "$XDG_SESSION_TYPE" = "wayland" ]; then
            need_pkg wl-copy wl-clipboard
        fi
        need_pkg "" portaudio19-dev
        need_pkg ffmpeg ffmpeg
        ;;
    *)
        echo "[WARN] Unsupported distribution: install these manually:"
        echo "       ydotool, portaudio (+headers), ffmpeg, wl-clipboard (Wayland), libnotify, pulseaudio-utils, a C compiler"
        ;;
esac

if [ ${#MISSING_PKGS[@]} -gt 0 ]; then
    echo "[SETUP] Installing system packages: ${MISSING_PKGS[*]}"
    case "$PKG_MGR" in
        pacman) sudo pacman -S --needed --noconfirm "${MISSING_PKGS[@]}" ;;
        apt)    sudo apt install -y "${MISSING_PKGS[@]}" ;;
    esac
    echo ""
fi

echo "[OK] System dependencies installed"

# ---- Setup input group and uinput permissions ----
echo ""
echo "[SETUP] Configuring permissions for ydotool and evdev..."

# Add user to input group if not already a member
if ! id -nG "$USER" | grep -qw input; then
    echo "[SETUP] Adding $USER to 'input' group..."
    sudo usermod -aG input "$USER"
    NEEDS_RELOGIN=true
    echo "[OK] Added to input group (requires logout/login to take effect)"
else
    echo "[OK] Already in 'input' group"
fi

# Create udev rule for /dev/uinput
UINPUT_RULE="/etc/udev/rules.d/99-uinput.rules"
if [ ! -f "$UINPUT_RULE" ]; then
    echo "[SETUP] Creating udev rule for /dev/uinput..."
    echo 'KERNEL=="uinput", MODE="0660", GROUP="input"' | sudo tee "$UINPUT_RULE" > /dev/null
    sudo udevadm control --reload-rules
    sudo udevadm trigger
    echo "[OK] udev rule created"
else
    echo "[OK] udev rule already exists"
fi

# Ensure uinput module is loaded
if ! lsmod | grep -q uinput; then
    echo "[SETUP] Loading uinput kernel module..."
    sudo modprobe uinput
fi

# Ensure uinput loads on boot
if ! grep -q "^uinput$" /etc/modules-load.d/*.conf 2>/dev/null; then
    echo "uinput" | sudo tee /etc/modules-load.d/uinput.conf > /dev/null
    echo "[OK] uinput set to load on boot"
fi

# ---- Setup ydotoold systemd user service (only for ydotool v1.x+) ----
echo ""
echo "[SETUP] Checking ydotool version..."

YDOTOOL_SERVICE_DIR="$HOME/.config/systemd/user"
YDOTOOL_SERVICE="$YDOTOOL_SERVICE_DIR/ydotoold.service"

if command -v ydotoold &> /dev/null; then
    # ydotool v1.x+ has a separate daemon
    mkdir -p "$YDOTOOL_SERVICE_DIR"

    if [ ! -f "$YDOTOOL_SERVICE" ]; then
        YDOTOOLD_BIN="$(command -v ydotoold)"
        cat > "$YDOTOOL_SERVICE" << EOF
[Unit]
Description=ydotool daemon (user)
Documentation=man:ydotoold(8)

[Service]
ExecStart=$YDOTOOLD_BIN
Restart=on-failure
RestartSec=3

[Install]
WantedBy=default.target
EOF
        echo "[OK] Created ydotoold user service"
    else
        echo "[OK] ydotoold service already exists"
    fi

    systemctl --user daemon-reload

    if systemctl --user enable ydotoold.service 2>/dev/null; then
        echo "[OK] ydotoold service enabled"
    fi

    if systemctl --user start ydotoold.service 2>/dev/null; then
        echo "[OK] ydotoold service started"
    else
        echo "[WARN] Could not start ydotoold now (may need logout/login for group permissions)"
    fi
else
    # ydotool v0.1.x works without a daemon
    echo "[OK] ydotool v0.1.x detected (no daemon needed)"

    # Clean up any stale ydotoold service from a previous install
    if [ -f "$YDOTOOL_SERVICE" ]; then
        systemctl --user stop ydotoold.service 2>/dev/null || true
        systemctl --user disable ydotoold.service 2>/dev/null || true
        rm -f "$YDOTOOL_SERVICE"
        systemctl --user daemon-reload
        echo "[OK] Removed stale ydotoold service"
    fi
fi

# ---- Create Python venv ----
echo ""
echo "[SETUP] Creating virtual environment..."
"$PYTHON" -m venv venv

echo "[SETUP] Installing Python dependencies..."
source venv/bin/activate
pip install --upgrade pip -q
# RealtimeSTT 1.2.0 caps Requires-Python at <3.13 (CI matrix only); it runs fine on newer Python
pip install --ignore-requires-python -r requirements.txt

# ---- Setup whisper-dictate systemd user service ----
echo ""
echo "[SETUP] Configuring whisper-dictate service..."

WHISPER_SERVICE_DIR="$HOME/.config/systemd/user"
WHISPER_SERVICE="$WHISPER_SERVICE_DIR/whisper-dictate.service"

mkdir -p "$WHISPER_SERVICE_DIR"

cat > "$WHISPER_SERVICE" << EOF
[Unit]
Description=Linux Whisper Dictation

[Service]
Type=simple
WorkingDirectory=$SCRIPT_DIR
ExecStart=$SCRIPT_DIR/venv/bin/python $SCRIPT_DIR/whisper_dictate.py
Restart=on-failure
RestartSec=5
TimeoutStartSec=120
StandardOutput=journal
StandardError=journal
Environment="PULSE_PROP_media.role=music"

[Install]
WantedBy=default.target
EOF
echo "[OK] Created whisper-dictate user service"

systemctl --user daemon-reload

if systemctl --user enable whisper-dictate.service 2>/dev/null; then
    echo "[OK] whisper-dictate service enabled"
fi

if systemctl --user start whisper-dictate.service 2>/dev/null; then
    echo "[OK] whisper-dictate service started"
else
    echo "[WARN] Could not start whisper-dictate now (may need logout/login for group permissions)"
fi

echo ""
echo "========================================"
echo "  Installation Complete!"
echo "========================================"
echo ""

if [ "$NEEDS_RELOGIN" = true ]; then
    echo "  IMPORTANT: You were added to the 'input' group."
    echo "  You MUST log out and log back in for this to take effect."
    echo ""
fi

echo "  The whisper-dictate service is installed and will auto-start on login."
echo ""
echo "  Useful commands:"
echo "    systemctl --user status whisper-dictate    # Check status"
echo "    systemctl --user restart whisper-dictate   # Restart"
echo "    systemctl --user stop whisper-dictate      # Stop"
echo "    journalctl --user -u whisper-dictate -f    # View logs"
echo ""
echo "  To run manually instead (stop the service first):"
echo "    systemctl --user stop whisper-dictate"
echo "    ./run.sh"
echo ""
