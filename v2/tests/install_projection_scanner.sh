#!/bin/bash
# Только подготовка тестового хоста. Ни зеркало, ни шлюз эту команду не вызывают.
set -euo pipefail
umask 077
if [[ $# -lt 1 || $# -gt 2 || -e $1 || -L $1 || $(uname -sm) != "Linux x86_64" ]]; then
    echo 'Укажите новый каталог на Linux x86_64 и, необязательно, локальный архив Gitleaks 8.30.1.' >&2
    exit 2
fi
target=$(realpath -m -- "$1")
archive=gitleaks_8.30.1_linux_x64.tar.gz
release=https://github.com/gitleaks/gitleaks/releases/download/v8.30.1
# Официальный релиз 83d9cd684c87d95d656c1458ef04895a7f1cbd8e, MIT.
package=551f6fc83ea457d62a0d98237cbad105af8d557003051f41f3e7ca7b3f2470eb
binary=88f91962aa2f93ac6ab281d553b9e125f5197bbbce38f9f2437f7299c32e5509
license=e3884b252b3bfc045e55be43a34d1e80da070bc6f804ac95bf4660e97d62ebc6
work=$(mktemp -d)
trap 'rm -rf -- "$work"' EXIT
if [[ $# = 2 ]]; then
    cp -- "$2" "$work/$archive"
else
    curl -q --fail --silent --show-error --location --retry 2 --max-time 120 --proto '=https' \
        "$release/$archive" --output "$work/$archive"
fi
cd "$work"
printf '%s  %s\n' "$package" "$archive" | sha256sum --strict -c -
tar --no-same-owner -xzf "$archive" gitleaks LICENSE
printf '%s  gitleaks\n%s  LICENSE\n' "$binary" "$license" | sha256sum --strict -c -
mkdir -- "$target"
install -m 0400 LICENSE "$target/LICENSE"
install -m 0500 gitleaks "$target/gitleaks"
