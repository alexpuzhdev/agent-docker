#!/bin/bash
# Статус подключённого зеркала хоста обязан совпадать с тем, доступен ли Git
# агенту на самом деле. Подставной docker изображает контейнер шлюза в разных
# режимах; node не нужен: настройку шлюза docker отдаёт готовой строкой.
set -euo pipefail
source_root=$(cd "$(dirname "$0")/../.." && pwd -P)
work=$(mktemp -d)
trap 'rm -rf -- "$work"' EXIT
unset REPO GIT_WRITE GIT_WRITE_BRANCH GIT_READ_BRANCHES VM
for tool in flock python3; do command -v "$tool" >/dev/null || { echo "Для теста нужен $tool." >&2; exit 1; }; done

mkdir -p "$work/project" "$work/bin" "$work/state/vm-02/git"
cp -R "$source_root/.env.example" "$source_root/v2" "$work/project/"
state=$(cd "$work/state" && pwd -P)/vm-02
token=fixture_mirror_token_0004
printf '{"repository":"owner/repository","token":"%s","write":true,"writeBranch":"agent/task"}\n' "$token" \
    > "$state/git/repository.json"
cat > "$work/bin/docker" <<'EOF'
#!/bin/bash
printf '%s\n' "$*" >> "$FAKE_DOCKER_LOG"
# FAKE_PROXY: пусто — контейнера шлюза нет, иначе <mirror|direct>-<running|stopped>.
mode=${FAKE_PROXY%-*} running=${FAKE_PROXY#*-}
case " $* " in
    *' --settings /repository.json '*)
        if test "${FAKE_GIT_WRITE:-true}" = true; then
            printf 'github https://github.com owner/repository true agent/task\n'
        else
            printf 'github https://github.com owner/repository false\n'
        fi
        ;;
    *' ps -a -q proxy '*) exit 2 ;;
    *' ps --all --quiet '*"com.docker.compose.project=agent-docker-v2-vm-02"*"com.docker.compose.service=proxy"*)
        test -z "$FAKE_PROXY" || echo proxy-id ;;
    *' ps -q proxy '*) test -z "$FAKE_PROXY" || test "$running" != running || echo proxy-id ;;
    *' inspect '*)
        if [[ $* == *.State.Running* ]]; then
            if [[ $running = running ]]; then echo true; else echo false; fi
        fi
        printf '/host-git %s/git-host-public false\n/host-git-ipc %s/git-host-ipc false\n' "$FAKE_STATE" "$FAKE_STATE"
        if [[ $mode = mirror ]]; then
            printf '/config/git %s/git-host-empty/config false\n/mirror %s/git-host-empty/mirror true\n' "$FAKE_STATE" "$FAKE_STATE"
        else
            printf '/config/git %s/git false\n/mirror %s/git-mirror true\n' "$FAKE_STATE" "$FAKE_STATE"
        fi
        ;;
esac
exit 0
EOF
chmod +x "$work/bin/docker"
export PATH="$work/bin:$PATH" V2_STATE_DIR="$work/state" FAKE_DOCKER_LOG="$work/docker.log" FAKE_STATE="$state"

run_status() {
    : > "$FAKE_DOCKER_LOG"
    set +e
    output=$(cd "$work/project" && FAKE_PROXY=$1 VM=vm-02 bash v2/manage.sh vm-git-status 2>&1 </dev/null)
    status=$?
    set -e
}
check() { "$@" || { printf 'Провал (строка %s): %s\nКод: %s\nВывод:\n%s\n' "${BASH_LINENO[0]}" "$*" "$status" "$output" >&2; exit 1; }; }
has() { grep -qF -- "$1" <<<"$output"; }
lacks() { ! has "$1"; }

mkdir -p "$state/git-host-public/view-abcdefgh12" "$state/git-host-private"
printf 'view-abcdefgh12\n' > "$state/git-host-public/current"

# Зеркало подключено и шлюз работает: Git доступен только для чтения.
run_status mirror-running
check test "$status" -eq 0
check has 'Режим: зеркало хоста, только чтение.'
check has 'Git в госте: доступен'
check lacks 'host-activate'
check lacks "$token"

FAKE_GIT_WRITE=false run_status mirror-running
check has 'Режим: зеркало хоста, только чтение.'
check has 'Git в госте: доступен'
check lacks 'host-writer'

# Зеркало подключено, но шлюз остановлен (atrice stop): Git недоступен, и
# подсказка не должна звать подключать то, что уже подключено.
run_status mirror-stopped
check test "$status" -eq 0
check has 'шлюз остановлен'
check has 'Git в госте: недоступен'
check lacks 'host-activate'
check lacks 'Git в госте: доступен'

# Зеркало опубликовано, а шлюз работает в обычном режиме: агент видит Git по
# прежней настройке — с записью в agent/task, и статус обязан это сказать.
run_status direct-running
check test "$status" -eq 0
check has 'не подключено'
check has 'Режим: чтение и запись'
check has 'Разрешённая ветка: agent/task'
check has 'atrice git host-activate vm-02'
check has 'Git в госте: доступен'
check lacks 'Режим: зеркало хоста'

# Контейнера шлюза нет: при запуске ВМ он сразу подключит зеркало.
run_status ''
check test "$status" -eq 0
check has 'Git в госте: недоступен'
check lacks 'host-activate'

# Сокет публикации остался от завершённого обработчика: публикации нет, и
# статус не должен создавать файл блокировки, проверяя это.
mkdir -p "$state/git-host-ipc"
python3 -c 'import socket, sys; socket.socket(socket.AF_UNIX).bind(sys.argv[1])' "$state/git-host-ipc/publish.sock"
run_status mirror-running
check test "$status" -eq 0
check has 'Режим: зеркало хоста, только чтение.'
check has 'atrice git host-writer vm-02'
check test ! -e "$state/git-host-private/writer.lock"

# Обработчик публикации держит блокировку: доступна и публикация в work.
exec 7>"$state/git-host-private/writer.lock"
flock -n 7
run_status mirror-running
check test "$status" -eq 0
check has 'Режим: зеркало хоста, чтение и публикация в work.'
check has 'Git в госте: доступен'
exec 7>&-

check lacks "$token"
check test "$(grep -cF -- "$token" "$FAKE_DOCKER_LOG")" -eq 0
printf 'test_vm_git_mirror_status: ok\n'
