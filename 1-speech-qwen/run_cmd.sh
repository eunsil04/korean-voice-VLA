#!/usr/bin/env bash
# Korean speech -> one fixed English command. See ./run_cmd.sh --help
cd "$(dirname "$0")"
export HF_HOME="$PWD/hf_cache"
export TRANSFORMERS_VERBOSITY=error
export PYTHONWARNINGS=ignore
exec .venv/bin/python command_match.py "$@"
