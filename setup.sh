#!/bin/sh
# Unified setup; the legacy install.sh remains the panel-only installer.
set -eu
HERE=$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)
exec python3 "$HERE/scripts/stack_setup.py" "$@"
