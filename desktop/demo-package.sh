#!/usr/bin/env bash
# Unversioned development fixture. Never ship a broker, account or release installer.
set -euo pipefail
cd -- "$(dirname -- "$0")/.."
dest=$(realpath -m -- "${1:-dist}")
mkdir -p -- "$dest"
name=atrice-desktop-demo
temp=$(mktemp -d)
trap 'rm -rf -- "$temp"' EXIT
stage=$temp/$name
mkdir -p "$stage/app"
install -m 755 desktop/run-demo "$stage"
install -m 644 desktop/DESKTOP_DEMO.md "$stage/README.md"
install -m 644 desktop/desk_{app,demo,git,model,panes,pty,terminal,view,widgets,window}.py \
    desktop/{widgets,consent,notebook}.py desktop/atrice.{css,svg} desktop/desk.css "$stage/app"
chmod 755 "$stage" "$stage/app"
(
    cd "$stage"
    LC_ALL=C sha256sum run-demo README.md app/* > MANIFEST.sha256
    chmod 644 MANIFEST.sha256
)
tar --sort=name --format=gnu --mtime=@0 --owner=0 --group=0 --numeric-owner \
    -C "$temp" -cf - "$name" | gzip -n -9 > "$dest/$name.tar.gz"
(cd "$dest" && sha256sum "$name.tar.gz" | tee "$name.tar.gz.sha256")
