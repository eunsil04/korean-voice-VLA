#!/usr/bin/env bash
# Start the ArmStrong dashboard server on the Jetson (background, low CPU priority).
# Usage: ./start_dashboard.sh [--foreground] [--port 8765]
set -euo pipefail
cd -- "$(dirname -- "${BASH_SOURCE[0]}")"
mkdir -p run
if [[ -f run/dashboard.pid ]] && kill -0 "$(cat run/dashboard.pid)" 2>/dev/null; then
    echo "already running (pid $(cat run/dashboard.pid)) · ./stop_dashboard.sh to stop"
    exit 0
fi
# nice/ionice: never compete with the robot control loop or the TensorRT server.
CMD=(nice -n 10 ionice -c3 /usr/bin/python3 -u server/dashboard.py --config config.json)
if [[ ${1:-} == --foreground ]]; then
    shift
    exec "${CMD[@]}" "$@"
fi
nohup "${CMD[@]}" "$@" >>run/dashboard.log 2>&1 &
echo $! > run/dashboard.pid
sleep 1
if kill -0 "$(cat run/dashboard.pid)" 2>/dev/null; then
    PORT=$(python3 -c "import json;print(json.load(open('config.json'))['port'])")
    echo "dashboard running (pid $(cat run/dashboard.pid)) · log run/dashboard.log"
    for ip in $(hostname -I); do echo "  http://$ip:$PORT/"; done
else
    echo "failed to start; see run/dashboard.log"; tail -5 run/dashboard.log; exit 1
fi
