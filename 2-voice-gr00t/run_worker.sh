#!/usr/bin/env bash
cd -- "$(dirname -- "$0")" || exit 1
QWEN_DIR="${QWEN_CMD_DIR:-/mnt/ssd/Qwen}"
export HF_HOME="$QWEN_DIR/hf_cache"
export TRANSFORMERS_VERBOSITY=error
export PYTHONWARNINGS=ignore
export PYTHONDONTWRITEBYTECODE=1
# Use the installed model snapshots without refreshing the shared cache.
export HF_HUB_OFFLINE=1
# Microphone: VOICE_MIC_DEVICE if set, else the first of USB ENC / C922 webcam that is not silent
# (an unplugged USB ENC records pure zeros, which makes the ASR echo its hint words).
pick_mic() {
    local dev rms
    for dev in "plughw:CARD=Device,DEV=0" "plughw:CARD=Webcam,DEV=0"; do
        rms=$(timeout 5 arecord -q -D "$dev" -f S16_LE -r 16000 -c 1 -d 1 -t raw 2>/dev/null | python3 -c \
            "import sys,array,math; a=array.array('h',sys.stdin.buffer.read()); print(math.sqrt(sum(x*x for x in a)/len(a))/32768 if a else 0)" 2>/dev/null || echo 0)
        if python3 -c "import sys; sys.exit(0 if float('${rms:-0}') > 0.0005 else 1)" 2>/dev/null; then
            echo "[mic] $dev (level $rms)" >&2
            echo "$dev"
            return
        fi
        echo "[mic] $dev is silent, skipping" >&2
    done
    echo "plughw:CARD=Device,DEV=0"
}
MIC="${VOICE_MIC_DEVICE:-$(pick_mic)}"
# ARMSTRONG-TAP: mirror voice events to the exhibition dashboard (/mnt/ssd/sy). Undo: /mnt/ssd/sy/bridge/uninstall_voice_tap.sh
ENTRY=voice_worker.py; TAP="/mnt/ssd/sy/bridge/voice_tap.py"
[[ -f "$TAP" && -z "${ARMSTRONG_NO_TAP:-}" ]] && ENTRY="$TAP"
exec "$QWEN_DIR/.venv/bin/python" -u "$ENTRY" --mic-device "$MIC" "$@"
