#!/bin/bash
# Проверка целей vm-proxy-check и vm-proxy с адресом из PROXY_URL_FD:
# проверка ничего не записывает, замена сохраняет прежний адрес, а если шлюз
# с новым адресом не поднялся, прежний возвращается. Docker подставной.
set -euo pipefail
source_root=$(cd "$(dirname "$0")/../.." && pwd -P)
work=$(mktemp -d)
trap 'rm -rf -- "$work"' EXIT
unset VM PROXY_URL_FD GIT_TOKEN_FD

mkdir -p "$work/project" "$work/bin" "$work/state/vm-02"
cp -R "$source_root/Makefile" "$source_root/.env.example" "$source_root/v2" "$work/project/"
old='http://proxy.invalid:3128'
printf '2 4096 12\n' > "$work/state/vm-02/resources"

# Подставной docker: проверка прокси отказывает при FAKE_VERIFY_FAIL, шлюз
# «работает» при FAKE_GATEWAY и не поднимается, если в upstream адрес
# bad.invalid — так проверяется откат.
cat > "$work/bin/docker" <<'EOF'
#!/bin/bash
printf '%s\n' "$*" >> "$FAKE_DOCKER_LOG"
case "$1 ${2:-}" in
    'info --format'|'compose version'|'image inspect') exit 0 ;;
esac
if [[ $1 = run && $* = *check-upstream.cjs* ]]; then
    test -z "${FAKE_VERIFY_FAIL:-}" || { echo 'Проверка прокси не пройдена. Upstream отклонил соединение: 407' >&2; exit 1; }
    exit 0
fi
if [[ $1 = inspect ]]; then
    if grep -q bad.invalid "$V2_STATE_DIR/vm-02/upstream"; then echo 'false false'; else echo 'true false'; fi
    exit 0
fi
all=$*
rest=${all#*compose.yaml }
# shellcheck disable=SC2086
set -- $rest
case ${1:-} in
    ps) if [[ -n ${FAKE_GATEWAY:-} ]]; then echo gateway-id; fi ;;
esac
exit 0
EOF
chmod +x "$work/bin/docker"
export work PATH="$work/bin:$PATH" V2_STATE_DIR="$work/state" FAKE_DOCKER_LOG="$work/docker.log"

failures=0
target() {
    : > "$FAKE_DOCKER_LOG"
    local goal=$1 address=$2
    shift 2
    set +e
    output=$( (cd "$work/project" && printf '%s\n' "$address" | env "$@" PROXY_URL_FD=3 bash v2/manage.sh "$goal" 3<&0) 2>&1 </dev/null )
    status=$?
    set -e
}
check() {
    if "$@"; then
        printf 'OK     %s\n' "$*"
    else
        printf 'ПРОВАЛ (строка %s) %s\nКод: %s\nВывод:\n%s\n' "${BASH_LINENO[0]}" "$*" "$status" "$output" >&2
        failures=$((failures + 1))
    fi
}
saved() { test "$(cat "$work/state/vm-02/upstream")" = "$1"; }
has() { grep -qF -- "$1" <<<"$output"; }
called() { grep -qF -- "$1" "$FAKE_DOCKER_LOG"; }
no_secret_in_calls() { ! grep -qF -- 's3cret' "$FAKE_DOCKER_LOG"; }
no_candidates() { test -z "$(find "$work/state" -maxdepth 1 -name '.upstream.*' -print -quit)"; }

reset() { printf '%s\n' "$old" > "$work/state/vm-02/upstream"; rm -f -- "$work/state/vm-02/upstream.previous"; }

# Проверка нового адреса: ничего не записывает, кандидат удаляется, адрес
# не виден в аргументах docker.
reset
target vm-proxy-check 'user:s3cret@new.invalid:3128' VM=vm-02
check test "$status" -eq 0
check has 'Прокси vm-02 отвечает.'
check saved "$old"
check no_candidates
check no_secret_in_calls
check called 'check-upstream.cjs'

# Проваленная проверка: отказ с причиной, файл прежний.
target vm-proxy-check 'user:s3cret@new.invalid:3128' VM=vm-02 FAKE_VERIFY_FAIL=1
check test "$status" -ne 0
check has '407'
check saved "$old"
check no_candidates

# Проверка сохранённого: без PROXY_URL_FD читается upstream ВМ.
set +e
output=$( (cd "$work/project" && env VM=vm-02 bash v2/manage.sh vm-proxy-check) 2>&1 </dev/null )
status=$?
set -e
check test "$status" -eq 0
check has 'Прокси vm-02 отвечает.'

# Замена при остановленном шлюзе: адрес записан, прежний сохранён, шлюз не
# пересоздаётся.
reset
target vm-proxy 'user:s3cret@new.invalid:3128' VM=vm-02
check test "$status" -eq 0
proxy_userinfo='user:s3cret'
check saved "http://${proxy_userinfo}@new.invalid:3128"
check test "$(cat "$work/state/vm-02/upstream.previous")" = "$old"
check has 'Шлюз не запущен'
check test "$(stat -c %a "$work/state/vm-02/upstream")" = 600
check no_secret_in_calls

# Замена при работающем шлюзе: шлюз пересоздан и здоров.
reset
target vm-proxy 'new.invalid:3128' VM=vm-02 FAKE_GATEWAY=1
check test "$status" -eq 0
check saved 'http://new.invalid:3128'
check called 'up -d --no-build --pull never --force-recreate proxy'
check has 'шлюз перезапущен'

# Шлюз с новым адресом не поднялся: прежний адрес возвращён, шлюз
# пересоздан снова, код — отказ.
reset
target vm-proxy 'bad.invalid:3128' VM=vm-02 FAKE_GATEWAY=1
check test "$status" -ne 0
check saved "$old"
check has 'Восстановлена прежняя настройка, шлюз работает.'
check test "$(grep -c 'force-recreate proxy' "$FAKE_DOCKER_LOG")" -eq 2

# Проваленная проверка при замене: ничего не записано, шлюз не тронут.
reset
target vm-proxy 'user:s3cret@new.invalid:3128' VM=vm-02 FAKE_GATEWAY=1 FAKE_VERIFY_FAIL=1
check test "$status" -ne 0
check saved "$old"
check test ! -f "$work/state/vm-02/upstream.previous"
check bash -c '! grep -q force-recreate "$FAKE_DOCKER_LOG"'

# Параллельная замена: вторая команда отказывает, файл не меняется.
reset
exec 7>"$work/state/.proxy-vm-02.lock"
flock 7
target vm-proxy 'new.invalid:3128' VM=vm-02
check test "$status" -ne 0
check has 'уже меняется другой командой'
check saved "$old"
exec 7>&-

printf '=== Итог: неудачных проверок %s ===\n' "$failures"
test "$failures" -eq 0
