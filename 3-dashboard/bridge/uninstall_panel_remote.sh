#!/usr/bin/env bash
# Restore voice_panel.py from the backup made by install_panel_remote.sh.
set -euo pipefail
TARGET="${1:-/mnt/ssd/voice-gr00t/piper_bench/voice_panel.py}"
BACKUP="$TARGET.orig-armstrong"
if ! grep -q "ARMSTRONG-REMOTE" "$TARGET"; then
    echo "remote not installed in $TARGET"
    exit 0
fi
[[ -f "$BACKUP" ]] || { echo "backup $BACKUP missing; restore manually"; exit 1; }
cp -p -- "$BACKUP" "$TARGET" && rm -f -- "$BACKUP"
echo "restored $TARGET (takes effect the next time the panel starts)"
