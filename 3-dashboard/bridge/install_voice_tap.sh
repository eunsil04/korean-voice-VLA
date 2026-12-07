#!/usr/bin/env bash
# Make /mnt/ssd/voice-gr00t/run_worker.sh start the voice worker through the ArmStrong tap.
# Changes only the final exec line; a backup is written next to it. Takes effect the next time
# "음성 인식 켜기" is pressed in the Piper panel (a running worker is not touched).
# Undo: /mnt/ssd/sy/bridge/uninstall_voice_tap.sh   ·  Bypass once: ARMSTRONG_NO_TAP=1
set -euo pipefail
TARGET="${1:-/mnt/ssd/voice-gr00t/run_worker.sh}"
BACKUP="$TARGET.orig-armstrong"
TAP="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)/voice_tap.py"

if grep -q "ARMSTRONG-TAP" "$TARGET"; then
    echo "already installed in $TARGET"
    exit 0
fi
[[ -e "$BACKUP" ]] || cp -p -- "$TARGET" "$BACKUP"

python3 - "$TARGET" "$TAP" <<'EOF'
import sys
path, tap = sys.argv[1], sys.argv[2]
text = open(path, encoding="utf-8").read()
old = 'exec "$QWEN_DIR/.venv/bin/python" -u voice_worker.py --mic-device "$MIC" "$@"'
if text.count(old) != 1:
    sys.exit(f"expected exec line not found exactly once in {path}; nothing changed")
new = (
    '# ARMSTRONG-TAP: mirror voice events to the exhibition dashboard (/mnt/ssd/sy). Undo: /mnt/ssd/sy/bridge/uninstall_voice_tap.sh\n'
    f'ENTRY=voice_worker.py; TAP="{tap}"\n'
    '[[ -f "$TAP" && -z "${ARMSTRONG_NO_TAP:-}" ]] && ENTRY="$TAP"\n'
    'exec "$QWEN_DIR/.venv/bin/python" -u "$ENTRY" --mic-device "$MIC" "$@"'
)
open(path, "w", encoding="utf-8").write(text.replace(old, new))
EOF
bash -n "$TARGET"
echo "installed: $TARGET (backup $BACKUP)"
echo "takes effect the next time the voice worker starts (패널의 '음성 인식 켜기')"
