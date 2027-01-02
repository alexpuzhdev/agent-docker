#!/usr/bin/env bash
# Reproducible, offline build. Only these source files enter the bundle.
set -euo pipefail
cd -- "$(dirname -- "$0")/.."
dest=$(realpath -m -- "${1:-dist}")
mkdir -p -- "$dest"
version=$(sed -n 's/^VERSION = "\([0-9.]*\)"$/\1/p' desktop/main.py)
[[ $version =~ ^0\.1\.[0-9]+$ ]]
name=atrice-desktop-$version-linux-amd64
tmp=$(mktemp -d)
trap 'rm -rf -- "$tmp"' EXIT
stage=$tmp/$name
mkdir -p "$stage/app"
install -m 755 desktop/install.sh "$stage"
install -m 644 desktop/{install.py,README.md,WORKSPACE.md,DESKTOP_DEMO.md} "$stage"
install -m 644 desktop/{main,notebook,handoff,panel,consent,widgets,share}.py desktop/atrice.{css,svg} "$stage/app"
install -m 644 desktop/desk_{app,demo,git,local,model,panes,pty,terminal,view,widgets,window}.py desktop/desk.css "$stage/app"
GOOS=linux GOARCH=amd64 GOAMD64=v1 CGO_ENABLED=0 GOTOOLCHAIN=local GOPROXY=off \
    go build -trimpath -buildvcs=false -ldflags="-s -w -buildid=" -o "$stage/app/atrice-note" ./desktop/broker
chmod 755 "$stage/app/atrice-note" "$stage" "$stage/app"
(
    cd "$stage"
    LC_ALL=C sha256sum install.py install.sh README.md WORKSPACE.md DESKTOP_DEMO.md app/* > MANIFEST.sha256
    chmod 644 MANIFEST.sha256
)
tar --sort=name --format=gnu --mtime=@0 --owner=0 --group=0 --numeric-owner \
    -C "$tmp" -cf - "$name" | gzip -n -9 > "$dest/$name.tar.gz"
(cd "$dest" && sha256sum "$name.tar.gz" | tee "$name.tar.gz.sha256")
