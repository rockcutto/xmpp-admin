#!/bin/sh
set -eu
cd "$(dirname "$0")/.."
if [ "$(id -u)" -eq 0 ]; then echo 'Run tests as non-root.' >&2; exit 1; fi
exec env PYTHONDONTWRITEBYTECODE=1 PYTHONPATH=src:tests "${PYTHON:-python3}" -m unittest discover -s tests -v
