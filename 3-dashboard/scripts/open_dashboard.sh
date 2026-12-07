#!/usr/bin/env bash
# On the LAPTOP (Linux/macOS): open the dashboard full screen in Chrome/Chromium kiosk mode.
# Usage: ./open_dashboard.sh <jetson-address> [port]      e.g. ./open_dashboard.sh 10.0.86.11
HOST="${1:?Jetson address (e.g. 10.0.86.11 or its Tailscale IP)}"; PORT="${2:-8765}"
URL="http://$HOST:$PORT/"
for b in google-chrome chromium chromium-browser "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome"; do
    if command -v "$b" >/dev/null 2>&1 || [[ -x "$b" ]]; then
        exec "$b" --kiosk --noerrdialogs --disable-session-crashed-bubble --user-data-dir="$HOME/.armstrong-kiosk" "$URL"
    fi
done
echo "Chrome not found; open $URL in any browser and press F (or double-click) for full screen."
