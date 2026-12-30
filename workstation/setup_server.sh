#!/usr/bin/env bash
# Install only the workstation runtime, never the desktop EEG dependencies.
set -euo pipefail
cd -- "$(dirname -- "$0")"
umask 077
if ! command -v cc >/dev/null; then
    echo "A C compiler is required for Triton. Install build-essential first." >&2
    exit 1
fi
if command -v uv >/dev/null; then
    [[ -x .venv/bin/python ]] || uv venv --managed-python --python 3.12 .venv
else
    [[ -x .venv/bin/python ]] || python3.12 -m venv .venv
fi
if ! .venv/bin/python -c 'import sysconfig, pathlib; raise SystemExit(not pathlib.Path(sysconfig.get_path("include"), "Python.h").is_file())'; then
    echo "Python.h is missing. Use uv managed Python or install python3.12-dev." >&2
    exit 1
fi
if command -v uv >/dev/null; then
    uv pip install --python .venv/bin/python -r requirements.txt
else
    .venv/bin/python -m pip install -r requirements.txt
fi
echo "Runtime ready. Run ./start_server.sh to select and serve a model."
