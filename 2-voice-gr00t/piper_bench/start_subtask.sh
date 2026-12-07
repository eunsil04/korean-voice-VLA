#!/usr/bin/env bash
# One window for both experiments; this launcher opens it on the sub_task experiment.
set -euo pipefail
cd -- "$(dirname -- "${BASH_SOURCE[0]}")"
export PYTHONDONTWRITEBYTECODE=1
exec /usr/bin/python3 app.py --profile subtask "$@"
