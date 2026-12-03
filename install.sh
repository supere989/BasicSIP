#!/bin/sh
set -eu

if ! command -v python3 >/dev/null 2>&1; then
    echo "Install Python 3.10 or newer, then run ./install.sh again." >&2
    exit 1
fi

repo=$(CDPATH='' cd -- "$(dirname -- "$0")" && pwd)
exec python3 "$repo/packaging/basicsip/install.py" "$@"
