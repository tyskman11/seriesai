#!/usr/bin/env sh
# Controlled, resumable download of the optional high-quality Wan 2.2 profile.
# It only writes into ../ComfyUI/ComfyUI/models and never deletes a completed file.
set -eu
ROOT=$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)
if [ -x "$ROOT/.venv/bin/python" ]; then PYTHON="$ROOT/.venv/bin/python"; else PYTHON="${PYTHON:-python3}"; fi
exec "$PYTHON" "$ROOT/app.py" --profile wan22-quality "$@"
