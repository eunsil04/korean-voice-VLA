#!/usr/bin/env bash
# Stop the dashboard server (SIGTERM → it closes its HTTP and UDP sockets and exits).
cd -- "$(dirname -- "${BASH_SOURCE[0]}")"
if [[ -f run/dashboard.pid ]] && kill -0 "$(cat run/dashboard.pid)" 2>/dev/null; then
    PID=$(cat run/dashboard.pid)
    kill -TERM "$PID"
    for _ in $(seq 20); do kill -0 "$PID" 2>/dev/null || break; sleep 0.25; done
    kill -0 "$PID" 2>/dev/null && kill -KILL "$PID"
    echo "stopped (pid $PID)"
else
    echo "not running"
fi
rm -f run/dashboard.pid
