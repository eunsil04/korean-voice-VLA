#!/usr/bin/env bash
# ArmStrong GUI 실행: 대시보드 + (꺼져 있으면) Piper 패널 · 음성 인식 · 카메라·로봇 연결 · GR00T 서버.
#   ./run_gui.sh               이 화면(Jetson 모니터)에 전체 화면 GUI
#   ./run_gui.sh --window      일반 창으로 열기 (Piper 패널 창과 나란히 볼 때)
#   ./run_gui.sh --no-browser  서버만 실행 (노트북 브라우저에서 http://pearl-jetson:8765/ 접속)
# 실행할 때 Piper 패널이 꺼져 있으면 띄우고, 음성 인식 · 카메라·로봇 연결 · GR00T 서버 중 꺼진 것을 켭니다
# (팔은 움직이지 않음). 끄려면 ARMSTRONG_NO_BRINGUP=1 ./run_gui.sh
# 대시보드 서버가 이미 떠 있으면(start_dashboard.sh 등) 그 서버를 그대로 쓰고 화면만 엽니다.
# 이 스크립트가 직접 띄운 서버만, 브라우저를 닫거나 Ctrl+C를 누를 때 함께 종료합니다.
set -uo pipefail
cd -- "$(dirname -- "${BASH_SOURCE[0]}")"
PORT=$(python3 -c "import json;print(json.load(open('config.json'))['port'])")
URL="http://localhost:$PORT/"
MODE="${1:-}"
mkdir -p run

SERVER=""
if curl -sf --max-time 2 "${URL}healthz" >/dev/null; then
    echo "대시보드 서버가 이미 실행 중입니다 · 그대로 사용합니다"
else
    nice -n 10 /usr/bin/python3 -u server/dashboard.py --config config.json >>run/dashboard.log 2>&1 &
    SERVER=$!
    cleanup() {
        kill -TERM "$SERVER" 2>/dev/null
        wait "$SERVER" 2>/dev/null
        echo "GUI 서버 종료"
    }
    trap cleanup EXIT
    trap 'exit 0' INT TERM
    for _ in $(seq 40); do
        curl -sf "${URL}healthz" >/dev/null && break
        kill -0 "$SERVER" 2>/dev/null || { echo "서버 시작 실패:"; tail -5 run/dashboard.log; exit 1; }
        sleep 0.25
    done
    echo "GUI 서버 실행 중 (pid $SERVER) · 로그 run/dashboard.log"
fi
if [[ -z ${DISPLAY:-} && -z ${WAYLAND_DISPLAY:-} ]]; then
    export DISPLAY=:1
fi

# ---- Piper 패널 + 음성 인식 + 카메라·로봇 연결 + GR00T 서버 (꺼져 있는 것만)
SOCK="${XDG_RUNTIME_DIR:-/run/user/$(id -u)}/armstrong-voice.sock"
send_panel() {  # $1 = command; prints the panel's reply or nothing
    python3 - "$SOCK" "$1" <<'PY' 2>/dev/null
import socket, sys
s = socket.socket(socket.AF_UNIX); s.settimeout(2); s.connect(sys.argv[1]); s.sendall(sys.argv[2].encode())
print(s.recv(16).decode().strip())
PY
}
if [[ -z ${ARMSTRONG_NO_BRINGUP:-} ]]; then
    if ! pgrep -f "^/usr/bin/python3 app.py --profile" >/dev/null; then
        echo "Piper 패널 실행 (/mnt/ssd/voice-gr00t/start.sh) · 로그 run/panel.log"
        setsid /mnt/ssd/voice-gr00t/start.sh >>run/panel.log 2>&1 </dev/null &
    fi
    reply=""
    for _ in $(seq 60); do                       # the panel opens its socket once its window is up
        reply=$(send_panel bringup)
        [[ -n $reply ]] && break
        sleep 0.5
    done
    case "$reply" in
        ok)      echo "음성 인식 · 카메라·로봇 연결 · GR00T 서버를 켭니다 (이미 켜진 것은 그대로, 음성 모델 약 40초)" ;;
        unknown) echo "지금 떠 있는 패널은 이전 버전입니다 · 패널을 닫고 다시 실행하면 자동 연결이 동작합니다" ;;
        *)       echo "패널에 연결하지 못했습니다 · 패널 창에서 직접 켜 주세요 (run/panel.log 확인)" ;;
    esac
fi

for ip in $(hostname -I); do echo "  노트북 접속: http://$ip:$PORT/"; done
echo "  또는 http://pearl-jetson:$PORT/"

if [[ $MODE != --no-browser ]]; then
    KIOSK=(--kiosk)
    [[ $MODE == --window ]] && KIOSK=(--new-window)
    # 별도 프로필이라 사용 중인 Firefox와 섞이지 않습니다.
    firefox --no-remote --profile "$(mktemp -d)" "${KIOSK[@]}" "$URL" >/dev/null 2>&1
    exit 0
fi
if [[ -n $SERVER ]]; then
    echo "Ctrl+C로 종료"
    wait "$SERVER"
fi
