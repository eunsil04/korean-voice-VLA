#!/usr/bin/env bash
# The official installer prompts for sudo inside this local terminal.
set -euo pipefail
bench_root="$1"
groot_src="$2"
mkdir -p "$bench_root/tmp"
exec 9>"$bench_root/operation.lock"
flock -n 9 || { echo '다른 작업을 먼저 종료하세요.'; exit 1; }
expected_rev=708617f5716c63fc0a327391492ea2b91977ae90
if [[ ! -d "$groot_src" ]]; then
    git init "$groot_src"
    git -C "$groot_src" remote add origin https://github.com/NVIDIA/Isaac-GR00T.git
fi
if ! git -C "$groot_src" rev-parse --verify HEAD >/dev/null 2>&1; then
    git -C "$groot_src" fetch --depth=1 origin "$expected_rev"
    git -C "$groot_src" checkout --detach "$expected_rev"
fi
[[ "$(git -C "$groot_src" rev-parse HEAD)" = "$expected_rev" ]] || { echo "Isaac-GR00T 버전 불일치"; exit 1; }
export PATH="$HOME/.local/bin:$PATH"
export UV_PROJECT_ENVIRONMENT="${GROOT_VENV:-$bench_root/venv}"
export TMPDIR="$bench_root/tmp"
export UV_CACHE_DIR="$bench_root/uv-cache"
export UV_LINK_MODE=hardlink
export MAX_JOBS="${MAX_JOBS:-4}"
cd "$groot_src"
bash scripts/deployment/orin/install_deps.sh
echo 'Orin 설치 완료. GUI에서 환경 점검을 실행하세요.'
