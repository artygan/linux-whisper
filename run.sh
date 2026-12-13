#!/bin/bash
# Run Linux Whisper Dictation (KDE Tray App)

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
cd "$SCRIPT_DIR"

# Check if venv exists
if [ ! -d "venv" ]; then
    echo "Virtual environment not found. Running install first..."
    ./install.sh
fi

exec "$SCRIPT_DIR/venv/bin/python" "$SCRIPT_DIR/whisper_dictate.py" "$@"
