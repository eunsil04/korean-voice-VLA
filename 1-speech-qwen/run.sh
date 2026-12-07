#!/usr/bin/env bash
# Korean speech -> English speech. See ./run.sh --help
cd "$(dirname "$0")"
export HF_HOME="$PWD/hf_cache"
export TRANSFORMERS_VERBOSITY=error
export PYTHONWARNINGS=ignore
exec .venv/bin/python s2st.py "$@"
