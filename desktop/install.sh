#!/bin/sh
set -eu
cd -P -- "$(dirname -- "$0")"
exec /usr/bin/python3 -I -B ./install.py "$@"
