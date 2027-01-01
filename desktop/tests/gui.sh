#!/usr/bin/env bash
# Installed user entry points only. All GUI input stays on a private X server.
set -euo pipefail
umask 077
ulimit -c 0
archive=$(realpath "$1")
cli=$(realpath "$2")
tests=$(cd -- "$(dirname -- "$0")" && pwd -P)
profile=$(mktemp -d)
trap 'rm -rf -- "$profile"' EXIT
mkdir -m 700 "$profile"/{run,config,data,cache,"Home Test"}
env -i PATH="$PATH" LANG=C.UTF-8 HOME="$profile/Home Test" TMPDIR="$profile" \
    XDG_RUNTIME_DIR="$profile/run" XDG_CONFIG_HOME="$profile/config" \
    XDG_DATA_HOME="$profile/data" XDG_CACHE_HOME="$profile/cache" \
    GI_TYPELIB_PATH="${GI_TYPELIB_PATH:-}" LD_LIBRARY_PATH="${LD_LIBRARY_PATH:-}" \
    GSETTINGS_BACKEND=memory GDK_BACKEND=x11 GTK_THEME=Adwaita \
    timeout 160 xvfb-run -a -s "-screen 0 1366x900x24 -nolisten tcp" \
    dbus-run-session -- bash -euo pipefail -c '
        cd "$TMPDIR"
        tar xzf "$1"
        cd atrice-desktop-*-linux-amd64
        sha256sum -c MANIFEST.sha256
        ./install.sh
        ./install.sh
        menu=$XDG_DATA_HOME/applications/io.github.alexpuzhdev.Atrice.desktop
        launcher=$HOME/.local/bin/atrice-desktop
        desktop-file-validate "$menu"
        test "$("$launcher" --version)" = "Atrice Desktop 0.1.24"
        xfwm4 --compositor=off > "$TMPDIR/wm.log" 2>&1 &
        wm=$!
        sleep 1
        /usr/bin/python3 -I -B "$2/gui.py" "$menu" "$launcher"
        /usr/bin/python3 -I -B "$2/terminal.py" "$3" "$TMPDIR/project"
        ./install.sh --remove
        test -s "$XDG_DATA_HOME/atrice-desktop/projects.json"
        test ! -e "$menu"
        test ! -e "$launcher"
        printf original > "$launcher"
        if ./install.sh; then exit 1; fi
        test "$(cat "$launcher")" = original
        kill "$wm"
    ' -- "$archive" "$tests" "$cli"
