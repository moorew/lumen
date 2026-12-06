#!/bin/sh
# Launch Lumen from its folder, using the bundled Python environment.
HERE="$(cd "$(dirname "$(readlink -f "$0")")" && pwd)"
cd "$HERE" && exec "$HERE/.venv/bin/python" -m lumen "$@"
