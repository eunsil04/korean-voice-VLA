#!/usr/bin/env bash
# Restore /mnt/ssd/voice-gr00t/run_worker.sh to its state before install_voice_tap.sh.
set -euo pipefail
TARGET="${1:-/mnt/ssd/voice-gr00t/run_worker.sh}"
BACKUP="$TARGET.orig-armstrong"
if ! grep -q "ARMSTRONG-TAP" "$TARGET"; then
    echo "tap not installed in $TARGET"
    exit 0
fi
if [[ -f "$BACKUP" ]]; then
    cp -p -- "$BACKUP" "$TARGET" && rm -f -- "$BACKUP"
else
    python3 - "$TARGET" <<'EOF'
import re, sys
path = sys.argv[1]
text = open(path, encoding="utf-8").read()
text = re.sub(r'# ARMSTRONG-TAP:.*\nENTRY=voice_worker.py; TAP=.*\n\[\[ -f "\$TAP".*\n'
              r'exec "\$QWEN_DIR/.venv/bin/python" -u "\$ENTRY"',
              'exec "$QWEN_DIR/.venv/bin/python" -u voice_worker.py', text)
open(path, "w", encoding="utf-8").write(text)
EOF
fi
bash -n "$TARGET"
echo "restored $TARGET (takes effect the next time the voice worker starts)"
