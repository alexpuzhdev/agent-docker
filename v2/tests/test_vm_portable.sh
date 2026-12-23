#!/bin/bash
set -euo pipefail
root=$(cd "$(dirname "$0")/../.." && pwd -P)
work=$(mktemp -d)
trap 'rm -rf -- "$work"' EXIT
export V2_STATE_DIR="$work/state" VM=vm-01 ARCHIVE="$work/backup.gpg"
mkdir -p "$V2_STATE_DIR/$VM" "$work/project/v2" "$work/bin"
cp "$root/.env.example" "$work/project/"
cp "$root/v2/"{manage,portable}.sh "$work/project/v2/"
cd "$work/project"
printf '2 2048 8\n' >"$V2_STATE_DIR/$VM/resources"
printf 'private\n' >"$V2_STATE_DIR/$VM/upstream"
cat >"$work/bin/docker" <<'DOCKER'
#!/bin/bash
case "$*" in
    "info --format "*|"compose version") exit 0 ;;
    *" ps -q vm") [[ ${CHECK:-} != fail ]] || exit 1; echo running ;;
    *" config --format json") echo '{"services":{"vm":{"volumes":[{"type":"volume","source":"a","target":"/guest"},{"type":"volume","source":"b","target":"/images"}]}},"volumes":{"a":{"name":"existing"},"b":{"name":"base"}}}' ;;
    "volume ls -q") echo existing ;;
    *) echo unexpected >>"$V2_STATE_DIR/unexpected"; exit 1 ;;
esac
DOCKER
chmod +x "$work/bin/docker"
export PATH="$work/bin:$PATH"
refuse() {
    local target=$1 message=$2
    if bash v2/manage.sh "$target" >"$work/log" 2>&1; then exit 1; fi
    grep -Fq "$message" "$work/log" || { cat "$work/log"; exit 1; }
    test ! -e "$V2_STATE_DIR/unexpected"
}
refuse vm-export 'остановите'
CHECK=fail refuse vm-export 'Не удалось проверить'
test ! -e "$ARCHIVE"
printf 'untouched' >"$ARCHIVE"
refuse vm-export 'уже существует'
refuse vm-import 'занят'
VM=vm-02 refuse vm-import 'Том уже существует'
test ! -e "$V2_STATE_DIR/vm-02"
test "$(cat "$ARCHIVE")" = untouched
test "$(cat "$V2_STATE_DIR/vm-01/upstream")" = private
echo 'Защита переноса ВМ проверена'
