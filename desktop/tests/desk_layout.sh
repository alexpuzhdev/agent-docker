#!/usr/bin/env bash
# Exercise the actual portable entry point. Optional captures use only a fresh fixture.
set -euo pipefail
umask 077
ulimit -c 0
archive=$(realpath "$1")
shots=-
if [[ -n ${2:-} ]]; then
    command -v import >/dev/null
    shots=$(realpath -m -- "$2")
    mkdir -m700 -- "$shots"
fi
tests=$(cd -- "$(dirname -- "$0")" && pwd -P)
profile=$(mktemp -d)
trap 'rm -rf -- "$profile"' EXIT
mkdir -m 700 "$profile"/{run,config,cache,"Home Test"}
tar xzf "$archive" -C "$profile"
env -i PATH="$PATH" LANG=C.UTF-8 HOME="$profile/Home Test" TMPDIR="$profile" \
    XDG_RUNTIME_DIR="$profile/run" XDG_CONFIG_HOME="$profile/config" XDG_CACHE_HOME="$profile/cache" \
    GI_TYPELIB_PATH="${GI_TYPELIB_PATH:-}" LD_LIBRARY_PATH="${LD_LIBRARY_PATH:-}" \
    GSETTINGS_BACKEND=memory GDK_BACKEND=x11 GTK_THEME=Adwaita \
    timeout 180 xvfb-run -a -s "-screen 0 2000x1190x24 -nolisten tcp" \
    dbus-run-session -- bash -euo pipefail -c '
        xfwm4 --compositor=off > "$TMPDIR/wm.log" 2>&1 &
        wm=$!
        sleep 1
        G_DEBUG=fatal-warnings /usr/bin/python3 -I -B "$1/desk_layout.py" \
            "$2" "$TMPDIR/atrice-desktop-demo/run-demo"
        kill "$wm"
    ' -- "$tests" "$shots"
