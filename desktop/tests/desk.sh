#!/usr/bin/env bash
# Private fixture only. No account, guest or external service is needed.
set -euo pipefail
umask 077
ulimit -c 0
archive=$(realpath "$1")
tests=$(cd -- "$(dirname -- "$0")" && pwd -P)
profile=$(mktemp -d)
trap 'rm -rf -- "$profile"' EXIT
mkdir -m 700 "$profile"/{run,config,data,cache,"Home Test"}
bash "$tests/../demo-package.sh" "$profile"
env -i PATH="$PATH" LANG=C.UTF-8 HOME="$profile/Home Test" TMPDIR="$profile" \
    XDG_RUNTIME_DIR="$profile/run" XDG_CONFIG_HOME="$profile/config" \
    XDG_DATA_HOME="$profile/data" XDG_CACHE_HOME="$profile/cache" \
    GI_TYPELIB_PATH="${GI_TYPELIB_PATH:-}" LD_LIBRARY_PATH="${LD_LIBRARY_PATH:-}" \
    GSETTINGS_BACKEND=memory GDK_BACKEND=x11 GTK_THEME=Adwaita \
    timeout 180 xvfb-run -a -s "-screen 0 1440x960x24 -nolisten tcp" \
    dbus-run-session -- bash -euo pipefail -c '
        cd "$TMPDIR"
        tar xzf "$1"
        tar xzf atrice-desktop-demo.tar.gz
        cd atrice-desktop-*-linux-amd64
        ./install.sh
        xfwm4 --compositor=off > "$TMPDIR/wm.log" 2>&1 &
        wm=$!
        sleep 1
        export G_DEBUG=fatal-warnings
        /usr/bin/python3 -I -B "$2/desk_entry.py" \
            "$XDG_DATA_HOME/applications/io.github.alexpuzhdev.Atrice.desktop" \
            "$HOME/.local/bin/atrice-desktop"
        /usr/bin/python3 -I -B "$2/desk_gtk.py" "$HOME"/.local/lib/atrice-desktop/*
        ./install.sh --remove
        test -s "$XDG_DATA_HOME/atrice-desktop/projects.json"
        test -s "$XDG_DATA_HOME/atrice-desktop-preview/demo.json"
        kill "$wm"
    ' -- "$archive" "$tests"
