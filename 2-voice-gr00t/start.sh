#!/usr/bin/env bash
set -euo pipefail

export PIPER_BENCH_DIR=/mnt/ssd/gr00t-piper-bench-2026-11-26
export ISAAC_GROOT_DIR=/mnt/ssd/gr00t-piper-bench/Isaac-GR00T
export GROOT_VENV=/mnt/ssd/gr00t-piper-bench/venv
export PIPER_BENCH_PROFILE=main
export PYTHONDONTWRITEBYTECODE=1
export XDG_RUNTIME_DIR="${XDG_RUNTIME_DIR:-/run/user/$(id -u)}"
export DBUS_SESSION_BUS_ADDRESS="${DBUS_SESSION_BUS_ADDRESS:-unix:path=$XDG_RUNTIME_DIR/bus}"

if [[ -z ${DISPLAY:-} && -z ${WAYLAND_DISPLAY:-} ]]; then
    while IFS= read -r assignment; do
        case "$assignment" in
            DISPLAY=*|XAUTHORITY=*|WAYLAND_DISPLAY=*)
                # systemctl emits shell-escaped assignments, including paths with spaces.
                eval "export $assignment"
                ;;
        esac
    done < <(systemctl --user show-environment)
fi

cd -- "$(dirname -- "${BASH_SOURCE[0]}")/piper_bench"
exec /usr/bin/python3 app.py --profile main "$@"
