#!/bin/bash
set -euo pipefail
fail() { printf '%s\n' "$*" >&2; exit 1; }
# Форма Git в меню atrice передаёт токен отдельным дескриптором: в аргументы
# и окружение он не попадает. Дескриптор читается сразу и закрывается, чтобы
# его не унаследовали docker и другие дочерние процессы. Без GIT_TOKEN_FD
# токен по-прежнему спрашивается в терминале со скрытым вводом.
git_token=
if [[ -n ${GIT_TOKEN_FD:-} ]]; then
    set +x
    [[ $GIT_TOKEN_FD =~ ^[3-9]$ ]] || fail 'GIT_TOKEN_FD задаёт дескриптор от 3 до 9.'
    IFS= read -r git_token <&"$GIT_TOKEN_FD" || test -n "$git_token" || fail 'Токен Git не передан.'
    exec {GIT_TOKEN_FD}<&-
fi
# Форма прокси в меню atrice передаёт адрес так же, через PROXY_URL_FD.
# Без него адрес по-прежнему спрашивается в терминале.
proxy_url=
if [[ -n ${PROXY_URL_FD:-} ]]; then
    set +x
    [[ $PROXY_URL_FD =~ ^[3-9]$ ]] || fail 'PROXY_URL_FD задаёт дескриптор от 3 до 9.'
    IFS= read -r proxy_url <&"$PROXY_URL_FD" || test -n "$proxy_url" || fail 'Адрес прокси не передан.'
    exec {PROXY_URL_FD}<&-
fi
cd "$(dirname "$0")/.."
root=$(pwd -P)
state_root=${V2_STATE_DIR:-$root/.v2-state}
image=agent-docker-v2:local
base_image=node:22-bookworm-slim
export V2_BASE_VOLUME=${V2_BASE_VOLUME:-agent-docker-v2-base}
project_prefix=${V2_PROJECT_PREFIX:-agent-docker-v2}
target=$1
umask 077
mkdir -p "$state_root"
state_root=$(cd "$state_root" && pwd -P)
cp -n .env.example .env

value() {
    awk -F= -v key="$1" '$1==key { sub(/^[^=]*=/, ""); print; exit }' .env
}
positive() { [[ $1 =~ ^[1-9][0-9]{0,5}$ ]]; }
compose() {
    local GIT_CONTAINER_CONFIG="$VM_STATE/git" GIT_CONTAINER_MIRROR="$VM_STATE/git-mirror" GIT_HOST_PUBLISHED_ROOT= GIT_HOST_PUBLISH_SOCKET=
    mkdir -p "$GIT_CONTAINER_CONFIG" "$GIT_CONTAINER_MIRROR" "$VM_STATE/git-host-public" "$VM_STATE/git-host-ipc"
    # Каталог проектов работает только через зеркала хоста: прямого режима с
    # токеном в контейнере шлюза для него нет.
    if test -f "$VM_STATE/git-host-public/current" || test -f "$VM_STATE/git-host-private/filter-required" ||
        test -f "$VM_STATE/git-host-private/projects.json"; then
        GIT_CONTAINER_CONFIG="$VM_STATE/git-host-empty/config"
        GIT_CONTAINER_MIRROR="$VM_STATE/git-host-empty/mirror"
        GIT_HOST_PUBLISHED_ROOT=/host-git
        GIT_HOST_PUBLISH_SOCKET=/host-git-ipc/publish.sock
        mkdir -p "$GIT_CONTAINER_CONFIG" "$GIT_CONTAINER_MIRROR"
    fi
    export GIT_CONTAINER_CONFIG GIT_CONTAINER_MIRROR GIT_HOST_PUBLISHED_ROOT GIT_HOST_PUBLISH_SOCKET
    local override="$root/v2/compose.$VM_NAME.local.yaml"
    local -a files=(-f "$root/v2/compose.yaml")
    if [[ $project_prefix = agent-docker-v2 && -f $override ]]; then
        files+=(-f "$override")
    fi
    docker compose --project-name "$project_prefix-$VM_NAME" "${files[@]}" "$@"
}
service_volumes() {
    compose config --format json | python3 -c '
import json
import re
import sys

try:
    config = json.load(sys.stdin)
    mounts = config["services"]["vm"]["volumes"]
    names = []
    for path in ("/guest", "/images"):
        mount, = (item for item in mounts if item["target"] == path)
        name = config["volumes"][mount["source"]]["name"]
        if mount["type"] != "volume" or not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_.-]*", name):
            sys.exit(1)
        names.append(name)
    if names[0] == names[1]:
        sys.exit(1)
    print(*names)
except (KeyError, TypeError, ValueError):
    sys.exit(1)
'
}
set_name() {
    VM_NAME=$1
    [[ $VM_NAME =~ ^vm-([0-9]{2,3})$ ]] || fail 'Выберите VM в формате vm-01.'
    local number=$((10#${BASH_REMATCH[1]}))
    (( number >= 1 && number <= 254 )) || fail 'Допустимы номера VM от 01 до 254.'
    local prefix=${VM_NETWORK_PREFIX:-$(value VM_NETWORK_PREFIX)}
    [[ $prefix =~ ^10\.([0-9]{1,3})$ ]] && (( 10#${BASH_REMATCH[1]} <= 255 )) ||
        fail 'VM_NETWORK_PREFIX должен иметь формат 10.число.'
    export VM_NAME VM_STATE="$state_root/$VM_NAME" VM_SUBNET="$prefix.$number.0/28" GATEWAY_IP="$prefix.$number.2"
    export HOST_UID="$(id -u)" HOST_GID="$(id -g)"
}
load_config() {
    local cpu ram disk
    if test -f "$VM_STATE/resources"; then
        read -r cpu ram disk < "$VM_STATE/resources"
        if [[ ${VCPU:-$cpu} != "$cpu" || ${RAM_MB:-$ram} != "$ram" || ${DISK_GB:-$disk} != "$disk" ]]; then
            fail 'Для этого гостя уже сохранены ресурсы. Запустите его с сохранёнными значениями.'
        fi
    else
        cpu=${VCPU:-${VM_VCPU:-$(value VM_VCPU)}}
        ram=${RAM_MB:-${VM_RAM_MB:-$(value VM_RAM_MB)}}
        disk=${DISK_GB:-${VM_DISK_GB:-$(value VM_DISK_GB)}}
    fi
    positive "$cpu" && positive "$ram" && positive "$disk" || fail 'CPU, RAM и диск должны быть положительными числами.'
    (( ram >= 512 && disk >= 4 )) || fail 'Для Debian задайте хотя бы 512 МиБ RAM и диск от 4 ГиБ.'
    export VM_CONFIG_VCPU=$cpu VM_CONFIG_RAM=$ram VM_CONFIG_DISK=$disk
}
verify_proxy() {
    local file=$1
    docker run --rm --pull never \
        --mount "type=bind,src=$root/v2,dst=/scripts,readonly" \
        --mount "type=bind,src=$file,dst=/upstream,readonly" \
        "$base_image" node /scripts/check-upstream.cjs /upstream
}
ensure_docker() {
    docker info --format '{{.ServerVersion}}' >/dev/null 2>&1 ||
        fail 'Docker daemon недоступен текущему пользователю.'
    docker compose version >/dev/null || fail 'Установите Docker Compose v2.'
}
ensure_base_image() {
    local file=$1
    if docker image inspect "$base_image" >/dev/null 2>&1; then return; fi
    command -v curl >/dev/null || fail 'Загрузите базовый образ Docker из среды с прокси либо установите curl для проверки прокси.'
    local proxy
    proxy=$(cat "$file")
    HTTPS_PROXY=$proxy https_proxy=$proxy curl -q --silent --fail --noproxy '' --max-time 15 \
        "https://downloads.claude.ai/claude-code/apt/stable/dists/stable/InRelease" -o /dev/null ||
        fail 'Прокси недоступен. Скачивание образа отменено.'
    test "$(docker info --format '{{if .HTTPSProxy}}yes{{end}}')" = yes ||
        fail 'Для загрузки базового образа настройте HTTPS-прокси Docker daemon либо загрузите образ из доверенной среды.'
    docker pull "$base_image"
}
# write_proxy_candidate записывает новый адрес прокси в файл-кандидат: из
# PROXY_URL_FD, если его передало меню, иначе из скрытого запроса в терминале.
write_proxy_candidate() {
    local candidate=$1 response=$proxy_url
    if [[ -z $response ]]; then
        if ! IFS= read -rs -p "HTTP-прокси для $VM_NAME, включая логин и пароль при необходимости: " response </dev/tty; then
            fail 'Для настройки прокси нужен интерактивный терминал или готовый файл upstream.'
        fi
        printf '\n' >&2
    fi
    test -n "$response" || fail 'Адрес прокси обязателен.'
    if [[ $response != *://* ]]; then response="http://$response"; fi
    printf '%s\n' "$response" > "$candidate"
}
configure_proxy() (
    local candidate
    candidate=$(mktemp "$state_root/.upstream.XXXXXX")
    trap 'rm -f -- "$candidate"' EXIT
    write_proxy_candidate "$candidate"
    ensure_base_image "$candidate"
    verify_proxy "$candidate"
    mkdir -p "$VM_STATE"
    mv -f "$candidate" "$VM_STATE/upstream"
)
# check_proxy проверяет прокси, ничего не записывая: новый адрес из
# PROXY_URL_FD или сохранённый upstream ВМ. Шлюз не трогается.
check_proxy() (
    local candidate=$VM_STATE/upstream
    if [[ -n $proxy_url ]]; then
        candidate=$(mktemp "$state_root/.upstream.XXXXXX")
        trap 'rm -f -- "$candidate"' EXIT
        write_proxy_candidate "$candidate"
    else
        test -f "$candidate" || fail "Прокси $VM_NAME не настроен."
    fi
    ensure_base_image "$candidate"
    verify_proxy "$candidate"
    printf 'Прокси %s отвечает.\n' "$VM_NAME"
)
# gateway_healthy ждёт, что пересозданный шлюз работает и не перезапускается:
# шлюз читает upstream при старте и с негодным адресом сразу завершается.
gateway_healthy() {
    local id state attempt
    for attempt in 1 2 3; do
        sleep 1
        id=$(compose ps -q proxy 2>/dev/null) || return 1
        id=${id%%$'\n'*}
        test -n "$id" || return 1
        state=$(docker inspect --format '{{.State.Running}} {{.State.Restarting}}' "$id" 2>/dev/null) || return 1
        [[ $state = 'true false' ]] || return 1
    done
}
restart_gateway() {
    compose up -d --no-build --pull never --force-recreate proxy && gateway_healthy
}
# replace_proxy меняет прокси настроенной ВМ под блокировкой. Новый адрес
# проверяется до записи; прежний сохраняется в upstream.previous. Если шлюз
# с новым адресом не поднялся, прежний возвращается и шлюз пересоздаётся
# снова. Шлюз пересоздаётся, только если он работал.
replace_proxy() (
    # Блокировка лежит в корне состояния: каталог ВМ появляется только после
    # успешной проверки, как и при первой настройке.
    exec 8>"$state_root/.proxy-$VM_NAME.lock"
    flock -n 8 || fail "Прокси $VM_NAME уже меняется другой командой. Повторите позже."
    local candidate restored=0
    candidate=$(mktemp "$state_root/.upstream.XXXXXX")
    trap 'rm -f -- "$candidate"' EXIT
    write_proxy_candidate "$candidate"
    ensure_base_image "$candidate"
    verify_proxy "$candidate"
    mkdir -p "$VM_STATE"
    if test -f "$VM_STATE/upstream"; then
        cp -p -- "$VM_STATE/upstream" "$VM_STATE/upstream.previous"
        restored=1
    fi
    mv -f -- "$candidate" "$VM_STATE/upstream"
    if ! test -f "$VM_STATE/resources" || ! docker image inspect "$image" >/dev/null 2>&1; then
        printf 'Прокси %s сохранён. Он вступит в силу при запуске.\n' "$VM_NAME"
        exit 0
    fi
    load_config
    if test -z "$(compose ps -q proxy)"; then
        printf 'Прокси %s сохранён. Шлюз не запущен: настройка вступит в силу при запуске.\n' "$VM_NAME"
        exit 0
    fi
    if restart_gateway; then
        printf 'Прокси %s сменён, шлюз перезапущен.\n' "$VM_NAME"
        exit 0
    fi
    if (( restored )); then
        cp -p -- "$VM_STATE/upstream.previous" "$VM_STATE/upstream"
        if restart_gateway; then
            fail "Шлюз $VM_NAME не поднялся с новым прокси. Восстановлена прежняя настройка, шлюз работает."
        fi
        fail "Шлюз $VM_NAME не поднялся с новым прокси. Прежняя настройка восстановлена, но шлюз не запущен: make vm-logs VM=$VM_NAME LOG_SERVICE=proxy"
    fi
    fail "Шлюз $VM_NAME не поднялся с новым прокси: make vm-logs VM=$VM_NAME LOG_SERVICE=proxy"
)
git_settings() {
    provider=${GIT_PROVIDER:-github}
    origin=${GIT_URL:-}
    repository=${REPO:-}
    mode=${GIT_WRITE:-0}
    branch=${GIT_WRITE_BRANCH:-}
    case $provider in
        github)
            [[ -z $origin || $origin = https://github.com ]] || fail 'GIT_URL задаётся только вместе с GIT_PROVIDER=gitlab.'
            origin=https://github.com
            [[ $repository =~ ^[a-zA-Z0-9][a-zA-Z0-9-]{0,38}/[a-zA-Z0-9][a-zA-Z0-9_.-]{0,99}$ && $repository != *.git ]] ||
                fail 'Укажите GitHub-репозиторий как REPO=owner/name.'
            ;;
        gitlab)
            origin=${origin%/}
            local host=${origin#https://}
            host=${host%%[:/]*}
            [[ ${#origin} -le 512 && $host != github.com && $host != *.github.com &&
                $origin =~ ^https://([a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?\.)*[a-z]([a-z0-9-]{0,61}[a-z0-9])?(:([1-9][0-9]{0,3}|[1-5][0-9]{4}|6[0-4][0-9]{3}|65[0-4][0-9]{2}|655[0-2][0-9]|6553[0-5]))?(/[a-zA-Z0-9_~-][a-zA-Z0-9_.~-]*)*$ ]] ||
                fail 'Укажите адрес сервера GitLab по DNS-имени как GIT_URL=https://gitlab.example.com.'
            [[ ${#repository} -le 1024 && $repository != *.git && $repository != *.atom &&
                $repository =~ ^[a-zA-Z0-9_][a-zA-Z0-9_.-]{0,254}(/[a-zA-Z0-9_][a-zA-Z0-9_.-]{0,254}){1,19}$ ]] ||
                fail 'Укажите проект GitLab как REPO=group/subgroup/project.'
            ;;
        *) fail 'Укажите GIT_PROVIDER=github или GIT_PROVIDER=gitlab.' ;;
    esac
    [[ $mode = 0 || $mode = 1 ]] || fail 'Укажите GIT_WRITE=0 или GIT_WRITE=1.'
    if [[ $mode = 1 ]]; then
        [[ ${#branch} -le 120 && $branch != main && $branch != master ]] && git_branch_name "$branch" ||
            fail 'Для записи укажите отдельную ветку через GIT_WRITE_BRANCH, например test/gateway-write.'
    else
        branch=''
    fi
    writable=false
    if [[ $mode = 1 ]]; then writable=true; fi
    git_read_mapping
}

# git_branch_name проверяет имя ветки upstream тем же правилом, что
# UPSTREAM_BRANCH в git-mirror.py: части через /, каждая с буквы или цифры,
# точка внутри части допустима, но не «..», не в конце части и не .lock.
git_branch_name() {
    [[ $1 =~ ^([a-zA-Z0-9]([a-zA-Z0-9_.-]*[a-zA-Z0-9_-])?/)*[a-zA-Z0-9]([a-zA-Z0-9_.-]*[a-zA-Z0-9_-])?$ &&
        $1 != *..* && ! $1 =~ \.lock(/|$) ]]
}

git_read_mapping() {
    local entry alias upstream
    local -a entries sorted
    local -A aliases=()
    read_aliases=''
    read_config='{}'
    test -n "${GIT_READ_BRANCHES:-}" || return 0
    [[ $GIT_READ_BRANCHES != ,* && $GIT_READ_BRANCHES != *, ]] ||
        fail 'Укажите ветки чтения в формате имя=ветка,имя=ветка.'
    IFS=, read -r -a entries <<<"$GIT_READ_BRANCHES"
    mapfile -t sorted < <(printf '%s\n' "${entries[@]}" | LC_ALL=C sort)
    read_config='{'
    for entry in "${sorted[@]}"; do
        alias=${entry%%=*}
        upstream=${entry#*=}
        [[ $entry = *=* && $alias =~ ^[a-z][a-z0-9-]{0,31}$ && $alias != main && $alias != work &&
            ${#upstream} -le 120 ]] && git_branch_name "$upstream" ||
            fail 'Укажите ветки чтения в формате имя=ветка. Имена main и work зарезервированы.'
        [[ ! -v "aliases[$alias]" ]] || fail 'Имена веток чтения должны быть уникальны.'
        aliases[$alias]=1
        read_aliases+="${read_aliases:+,}$entry"
        read_config+="\"$alias\":\"$upstream\","
    done
    read_config="${read_config%,}}"
}
write_git_config() (
    local token candidate label=GitHub pattern='^[a-zA-Z0-9_-]{10,512}$' field=repository mapping=''
    if [[ $provider = gitlab ]]; then label=GitLab pattern='^[a-zA-Z0-9_.-]{10,512}$' field=project; fi
    if [[ -n ${GIT_TOKEN_FD:-} ]]; then
        token=$git_token
    elif ! IFS= read -rs -p "Отдельный токен $label для $repository: " token </dev/tty; then
        fail 'Для настройки Git нужен интерактивный терминал.'
    else
        printf '\n' >&2
    fi
    [[ $token =~ $pattern ]] || fail "Недопустимый формат токена $label."
    mkdir -p "$VM_STATE/git"
    candidate=$(mktemp "$VM_STATE/git/.repository.XXXXXX")
    trap 'rm -f -- "$candidate"' EXIT
    if test -n "$read_aliases"; then mapping=',"readBranches":'"$read_config"; fi
    printf '{"provider":"%s","origin":"%s","%s":"%s","token":"%s","write":%s,"writeBranch":"%s"%s}\n' \
        "$provider" "$origin" "$field" "$repository" "$token" "$writable" "$branch" "$mapping" > "$candidate"
    if [[ ${1:-} = create ]]; then
        ln -T -- "$candidate" "$VM_STATE/git/repository.json" ||
            fail "Git-шлюз $VM_NAME уже настроен параллельной командой. Повторите vm-setup."
    else
        mv -f -- "$candidate" "$VM_STATE/git/repository.json"
    fi
    printf 'Git-шлюз настроен для %s. Адрес в госте: http://git.agent-docker.test/project.git\n' "$VM_NAME"
)
parse_git_settings() {
    local -a fields
    read -r -a fields <<<"$1"
    saved_reads=''
    if [[ ${fields[0]:-} = github || ${fields[0]:-} = gitlab ]] && [[ ${fields[1]:-} = https://* ]]; then
        saved_provider=${fields[0]} saved_origin=${fields[1]} saved_repository=${fields[2]:-}
        saved_writable=${fields[3]:-} saved_branch=${fields[4]:-}
        saved_reads=${fields[5]:-}
        if [[ $saved_branch = '-' ]]; then saved_branch=''; fi
    else
        saved_provider=github saved_origin=https://github.com saved_repository=${fields[0]:-}
        saved_writable=${fields[1]:-} saved_branch=${fields[2]:-}
    fi
    [[ -n $saved_repository && ( $saved_writable = true || $saved_writable = false ) ]]
}
gateway_supports_gitlab() (
    local id target probe output
    local operation=--settings expected='gitlab https://gitlab.probe.invalid probe/project false ' branches='{}'
    id=$(compose ps -q proxy 2>/dev/null || true)
    if [[ -n $id ]]; then
        target=$(docker inspect --format '{{.Image}}' "$id") || exit 1
    else
        target=$image
    fi
    docker image inspect "$target" >/dev/null 2>&1 || exit 1
    mkdir -p "$VM_STATE/git"
    probe=$(mktemp -d "$VM_STATE/git/.probe.XXXXXX")
    trap 'rm -rf -- "$probe"' EXIT
    if [[ ${1:-} = history ]]; then
        operation=--read-branches
        expected=reference=branch-source
        branches='{"reference":"branch-source"}'
    fi
    printf '{"provider":"gitlab","origin":"https://gitlab.probe.invalid","project":"probe/project","token":"probe-token-00000000","write":false,"writeBranch":"","readBranches":%s}\n' "$branches" \
        > "$probe/repository.json"
    output=$(docker run --rm --pull never --network none \
        --mount "type=bind,src=$probe/repository.json,dst=/probe.json,readonly" \
        "$target" node /opt/agent-docker/git-gateway.cjs "$operation" /probe.json 2>/dev/null) || exit 1
    [[ $output = "$expected" ]]
)
require_gitlab_gateway() {
    if [[ -n $read_aliases ]] && ! gateway_supports_gitlab history; then
        fail "Образ Git-шлюза $VM_NAME не поддерживает настройку веток чтения. Обновите образ перед настройкой."
    fi
    if [[ $provider = gitlab ]] && ! gateway_supports_gitlab; then
        fail "Образ Git-шлюза $VM_NAME не поддерживает GitLab. Выполните make vm-stop VM=$VM_NAME и make vm-setup VM=$VM_NAME, затем повторите настройку."
    fi
}
saved_git_settings() {
    docker run --rm --pull never --network none \
        --mount "type=bind,src=$root/v2,dst=/scripts,readonly" \
        --mount "type=bind,src=$VM_STATE/git/repository.json,dst=/repository.json,readonly" \
        "$base_image" node /scripts/git-gateway.cjs --settings /repository.json
}
host_git_proxy_active() {
    local id
    id=$(compose ps -q proxy 2>/dev/null) || return 1
    test -n "$id" || return 1
    local binds
    binds=$(docker inspect --format '{{range .Mounts}}{{println .Destination .Source .RW}}{{end}}' "$id") ||
        return 1
    grep -Fxq "/host-git $VM_STATE/git-host-public false" <<<"$binds" &&
        grep -Fxq "/config/git $VM_STATE/git-host-empty/config false" <<<"$binds" &&
        grep -Fxq "/mirror $VM_STATE/git-host-empty/mirror true" <<<"$binds"
}

# git_gateway_state описывает созданный контейнер шлюза: в каком режиме он
# создан и работает ли. Режим виден по точкам монтирования — переменные и
# тома compose() выбирает вместе, поэтому монтирования точно говорят, что
# обслуживает шлюз. Ответы: mirror-running, mirror-stopped, direct-running,
# direct-stopped, absent или unknown, если Docker не ответил.
git_gateway_state() {
    local id report kind=direct
    if ! id=$(docker ps --all --quiet \
        --filter "label=com.docker.compose.project=$project_prefix-$VM_NAME" \
        --filter 'label=com.docker.compose.service=proxy' 2>/dev/null); then
        printf 'unknown\n'
        return
    fi
    id=${id%%$'\n'*}
    if test -z "$id"; then
        printf 'absent\n'
        return
    fi
    if ! report=$(docker inspect --format '{{.State.Running}}{{println}}{{range .Mounts}}{{println .Destination .Source .RW}}{{end}}' "$id" 2>/dev/null); then
        printf 'unknown\n'
        return
    fi
    if grep -Fxq "/host-git $VM_STATE/git-host-public false" <<<"$report" &&
        grep -Fxq "/config/git $VM_STATE/git-host-empty/config false" <<<"$report" &&
        grep -Fxq "/mirror $VM_STATE/git-host-empty/mirror true" <<<"$report"; then
        kind=mirror
    fi
    if [[ ${report%%$'\n'*} = true ]]; then
        printf '%s-running\n' "$kind"
    else
        printf '%s-stopped\n' "$kind"
    fi
}
# git_writer_running сообщает, держит ли обработчик публикации свою
# блокировку. Читающая цель не создаёт файл блокировки: его нет — значит,
# обработчик не запускался.
git_writer_running() {
    test -S "$VM_STATE/git-host-ipc/publish.sock" &&
        test -f "$VM_STATE/git-host-private/writer.lock" &&
        ! flock -n "$VM_STATE/git-host-private/writer.lock" -c ':'
}
git_direct_mode() {
    if [[ $saved_writable = true && -n $saved_branch ]]; then
        printf 'Режим: чтение и запись\nРазрешённая ветка: %s\n' "$saved_branch"
    elif [[ $saved_writable = true ]]; then
        printf 'Режим: только чтение, запись включена без допустимой ветки\nРазрешённая ветка: нет\n'
    else
        printf 'Режим: только чтение\nРазрешённая ветка: нет\n'
    fi
}
# git_mirror_status печатает режим опубликованного зеркала так, как его видит
# агент: доступность Git решает работающий шлюз, а не наличие публикации.
git_mirror_status() {
    local gateway
    gateway=$(git_gateway_state)
    case $gateway in
        mirror-running)
            if git_writer_running; then
                printf 'Режим: зеркало хоста, чтение и публикация в work.\n'
            else
                printf 'Режим: зеркало хоста, только чтение.\n'
                if [[ $saved_writable = true && -n $saved_branch ]]; then
                    printf 'Публикация в work выключена. Включить: atrice git host-writer %s.\n' "$VM_NAME"
                fi
            fi
            printf 'Git в госте: доступен.\n'
            ;;
        mirror-stopped)
            printf 'Режим: зеркало хоста подключено, шлюз остановлен.\n'
            printf 'Git в госте: недоступен. Запустите ВМ: atrice up %s.\n' "$VM_NAME"
            ;;
        direct-running|direct-stopped)
            printf 'Зеркало хоста опубликовано, но не подключено: шлюз работает по обычной настройке.\n'
            git_direct_mode
            printf 'Для подключения выполните atrice git host-activate %s.\n' "$VM_NAME"
            if [[ $gateway = direct-running ]]; then
                printf 'Git в госте: доступен по обычной настройке.\n'
            else
                printf 'Git в госте: недоступен, шлюз остановлен.\n'
            fi
            ;;
        absent)
            printf 'Зеркало хоста опубликовано. Шлюз ещё не создан: он подключит зеркало при запуске ВМ.\n'
            printf 'Git в госте: недоступен. Запустите ВМ: atrice up %s.\n' "$VM_NAME"
            ;;
        *)
            printf 'Зеркало хоста опубликовано. Состояние шлюза проверить не удалось: Docker не ответил.\n'
            ;;
    esac
}

git_projects_status() {
    local gateway writer=()
    printf 'Git-шлюз %s\n' "$VM_NAME"
    if git_writer_running; then writer=(--writer-running); fi
    git_projects status "${writer[@]}" || fail 'Не удалось прочитать каталог Git-проектов.'
    gateway=$(git_gateway_state)
    case $gateway in
        mirror-running) printf 'Шлюз: работает с зеркалами хоста.\n' ;;
        mirror-stopped) printf 'Шлюз: остановлен. Git в госте недоступен. Запустите ВМ: atrice up %s.\n' "$VM_NAME" ;;
        direct-*) printf 'Шлюз: создан до подключения проектов. Выполните atrice git host-activate %s.\n' "$VM_NAME" ;;
        absent) printf 'Шлюз: ещё не создан, проекты подключатся при запуске ВМ.\n' ;;
        *) printf 'Шлюз: состояние проверить не удалось, Docker не ответил.\n' ;;
    esac
}

git_status() {
    local current saved_provider saved_origin saved_repository saved_writable saved_branch saved_reads
    if git_projects_enabled; then
        git_projects_status
        return
    fi
    if ! test -e "$VM_STATE/git/repository.json" && ! test -L "$VM_STATE/git/repository.json"; then
        printf 'Git-шлюз %s не настроен. Назначьте репозиторий: make vm-git VM=%s REPO=owner/name\n' "$VM_NAME" "$VM_NAME"
        return
    fi
    current=$(saved_git_settings) || {
        (( $? == 1 )) &&
            fail "Не удалось прочитать сохранённую настройку Git-шлюза $VM_NAME. Задайте её заново: make vm-git VM=$VM_NAME REPO=owner/name"
        fail "Не удалось проверить настройку Git-шлюза $VM_NAME: Docker не запустил парсер из образа $base_image."
    }
    parse_git_settings "$current" ||
        fail "Не удалось прочитать сохранённую настройку Git-шлюза $VM_NAME. Задайте её заново: make vm-git VM=$VM_NAME REPO=owner/name"
    if [[ $saved_provider = gitlab ]]; then
        printf 'Git-шлюз %s\nПровайдер: GitLab %s\nРепозиторий: %s\n' "$VM_NAME" "$saved_origin" "$saved_repository"
    else
        printf 'Git-шлюз %s\nПровайдер: GitHub\nРепозиторий: %s\n' "$VM_NAME" "$saved_repository"
    fi
    if test -f "$VM_STATE/git-host-public/current"; then
        git_mirror_status
    elif test -f "$VM_STATE/git-host-private/filter-required"; then
        printf 'Фильтр включён. Проверенное зеркало пока не опубликовано.\n'
        printf 'Git в госте: недоступен до публикации зеркала.\n'
    elif test -d "$VM_STATE/git-host-empty/config" && host_git_proxy_active; then
        printf 'Зеркало хоста отключено. Пересоздайте контейнер шлюза для возврата к обычному режиму.\n'
        printf 'Git в госте: недоступен до пересоздания шлюза.\n'
    else
        git_direct_mode
    fi
    if test -n "$saved_reads"; then printf 'Ветки чтения: %s\n' "$saved_reads"; fi
}
host_git_sync() (
    configured
    if git_projects_enabled; then
        host_git_projects_sync
        return
    fi
    test -f "$VM_STATE/git/repository.json" || fail 'Сначала назначьте репозиторий через atrice git.'
    host_git_sync_store "$VM_STATE/git/repository.json" "$VM_STATE/git-host-private" \
        "$VM_STATE/git-host-public" "${1:-}" ''
)

# git_projects_migration_ready проверяет шлюз до переноса /project.git в
# каталог: шлюз должен уже работать с зеркалом хоста (или ещё не быть
# создан), а его образ — понимать манифест проектов. Иначе после переноса
# старый шлюз продолжил бы искать прежний указатель и /project.git пропал бы.
# Ничего не меняет: образ проверяется в отдельном контейнере без сети.
git_projects_migration_ready() {
    local gateway proxy_image
    gateway=$(git_gateway_state)
    case $gateway in
        mirror-running|mirror-stopped|absent) ;;
        direct-*) fail 'Шлюз работает в прямом режиме. Сначала выполните host-sync и host-activate, затем перенос.' ;;
        *) fail 'Состояние шлюза проверить не удалось: Docker не ответил. Перенос не начат.' ;;
    esac
    if [[ $gateway != absent ]]; then
        local proxy_id
        proxy_id=$(docker ps --all --quiet \
            --filter "label=com.docker.compose.project=$project_prefix-$VM_NAME" \
            --filter 'label=com.docker.compose.service=proxy') ||
            fail 'Не удалось найти контейнер шлюза. Перенос не начат.'
        test -n "$proxy_id" || fail 'Контейнер шлюза исчез. Перенос не начат.'
        proxy_image=$(docker inspect --format '{{.Image}}' "${proxy_id%%$'\n'*}") ||
            fail 'Не удалось определить образ контейнера шлюза. Перенос не начат.'
        test -n "$proxy_image" || fail 'Не удалось определить образ контейнера шлюза. Перенос не начат.'
        docker run --rm --pull never --network none "$proxy_image" \
            node /opt/agent-docker/git-gateway.cjs --host-projects >/dev/null ||
            fail 'Образ шлюза не поддерживает Git-проекты. Установите новый образ; перенос не начат.'
    fi
}

# git_projects вызывает контракт каталога Git-проектов на хосте.
git_projects() {
    local -a deadline=()
    # Включает построение списка старых деревьев, правила хоста и сканер.
    if [[ $1 = projection ]]; then deadline=(timeout -k 5 180); fi
    "${deadline[@]}" python3 "$root/v2/host/git_projects.py" --state "$VM_STATE" "$@"
}
git_projects_enabled() { test -f "$VM_STATE/git-host-private/projects.json"; }

# host_git_sync_store обновляет и публикует одно хранилище: прежнее
# единственное назначение (store пуст) или проект каталога. Раскладка у них
# одна: приватный каталог с движком, правилами и доверенным CA и публичный с
# current и view-*. Для проекта каталога настройка движка записывается из
# каталога под блокировкой хранилища, а итог отмечается там же.
#
# Обращение движка к upstream ограничено GIT_HOST_SYNC_TIMEOUT секундами.
# Коды выхода: 3 — провайдер подтвердил отказ, проект снят с выдачи; 4 —
# временный сбой upstream (сеть, тайм-аут, TLS), он уже отмечен в каталоге и
# гостю без обязательной проверки остаётся последняя копия только для чтения.
# Код 9 — проекция отклонена. Прочие — сбой публикации на хосте.
host_git_sync_store() (
    local config=$1 private=$2 public=$3 lock_mode=$4 store=$5 approvals_store=${6:-$5}
    local -a approvals=()
    local location draft work old current pointer= view filter= audit= backup engine_status=0 ca= reason
    mkdir -p "$private" "$public"
    if [[ $lock_mode != locked ]]; then
        exec 9>"$private/publish.lock"
        flock 9
    fi
    git_switch_recover "$private" "$public" || exit 1
    if [[ -n $store ]]; then
        git_projects materialize "$store" --begin-sync || fail 'Проект снят с назначения или его настройка не читается.'
    fi
    work=$(mktemp -d "$private/job.XXXXXXXXXX")
    draft=
    trap 'rm -rf -- "$work" "$draft" "$pointer"' EXIT
    draft=$(mktemp -d "$work/view-XXXXXXXXXX")
    cp -- "$config" "$work/repository.json"
    if test -f "$private/ca.pem"; then
        ca="$work/ca.pem"
        cp -- "$private/ca.pem" "$ca"
    fi
    if test -f "$private/filter-rules.json"; then
        filter="$work/filter-rules.json"
        cp -- "$private/filter-rules.json" "$filter"
        touch "$private/filter-required"
        if test -f "$public/current"; then
            read -r backup < "$public/current"
            if [[ ! $backup =~ ^view-[a-zA-Z0-9]{10}$ ]] || ! test -f "$public/$backup/.filtered"; then
                rm -f -- "$public/current"
            fi
        fi
        for view in "$public"/view-*; do
            [[ ${view##*/} =~ ^view-[a-zA-Z0-9]{10}$ ]] || continue
            if ! test -f "$view/.filtered"; then mv -T -- "$view" "$work/${view##*/}"; fi
        done
    elif test -f "$private/filter-required"; then
        fail 'Правила фильтрации удалены. Восстановите filter-rules.json перед обновлением.'
    fi
    # Аудит всех выдаваемых веток и истории проходит перед любой публикацией,
    # с фильтром и без него: исключения по путям при этом не действуют.
    audit="$work/audit-rules.json"
    if test -f "$private/audit-rules.json"; then
        cp -- "$private/audit-rules.json" "$audit"
    else
        printf '{}\n' > "$audit"
    fi
    # Подтверждения визуальной проверки проекта: только для проекта каталога,
    # копия на время аудита, повторная сверка перед публикацией.
    if [[ -n $approvals_store ]] && test -f "$private/visual-approvals.json"; then
        cp -- "$private/visual-approvals.json" "$work/visual-approvals.json"
        approvals=(--approvals "$work/visual-approvals.json" --store "$approvals_store")
    fi
    location=$(env -u GIT_MIRROR_REMOTE -u GIT_MIRROR_UPSTREAM \
        GIT_HOST_DIRECT=1 GIT_HOST_STORE="$approvals_store" GIT_HOST_CONTENT_POLICY="$filter" GIT_HOST_CA_FILE="$ca" \
        GIT_MIRROR_ROOT="$private/engine" GIT_MIRROR_CONFIG="$work/repository.json" \
        timeout -k 10 "${GIT_HOST_SYNC_TIMEOUT:-600}" python3 "$root/v2/git-mirror.py" sync) || engine_status=$?
    if (( engine_status == 3 )); then
        if [[ -n $store ]]; then git_projects record "$store" revoked || true; fi
        printf 'Провайдер подтвердил отказ в доступе. Новая копия не опубликована.\n' >&2
        exit 3
    fi
    if (( engine_status != 0 )); then
        case $engine_status in
            4) reason=tls ;;
            6) reason=branch ;;
            124|137) reason=timeout ;;
            *) reason=network ;;
        esac
        if [[ -n $store ]]; then git_projects record "$store" failed --reason "$reason" || true; fi
        printf 'Хост не смог обновить Git-зеркало (%s). Новая копия не опубликована.\n' "$reason" >&2
        exit 4
    fi
    [[ $location =~ ^mirrors/[0-9a-f]{64}$ ]] || fail 'Не удалось определить путь очищенного зеркала.'
    local -a isolated_git=(env -i PATH="$PATH" GIT_CONFIG_NOSYSTEM=1 GIT_CONFIG_GLOBAL=/dev/null git)
    "${isolated_git[@]}" init -q --bare --template= --initial-branch=main "$draft/clean.git"
    "${isolated_git[@]}" -C "$draft/clean.git" fetch -q --atomic --no-tags --no-write-fetch-head \
        "$private/engine/$location/clean.git" 'refs/heads/*:refs/heads/*'
    "${isolated_git[@]}" -C "$draft/clean.git" symbolic-ref HEAD \
        "$("${isolated_git[@]}" -C "$private/engine/$location/clean.git" symbolic-ref HEAD)"
    if test -f "$VM_STATE/git-host-private/chat.json"; then
        python3 "$root/v2/host/chat_projection.py" "$work/repository.json" "$draft/clean.git" ||
            fail 'Ветки не прошли проверку выдачи.'
    fi
    cmp -s -- "$config" "$work/repository.json" ||
        fail 'Назначение Git-шлюза изменилось во время синхронизации. Повторите команду.'
    if [[ -n $ca ]]; then
        cmp -s -- "$ca" "$private/ca.pem" || fail 'Доверенный CA изменился во время синхронизации. Повторите команду.'
    elif test -f "$private/ca.pem"; then
        fail 'Доверенный CA изменился во время синхронизации. Повторите команду.'
    fi
    # Только подготовленный снимок после переименования веток чата. При
    # отказе не передаём его в отчёт прежнего аудита с путями и авторами.
    local -a gate=(projection "$approvals_store" "$work/repository.json" "$private/engine/$location"
                   "$draft/clean.git" "$work/projection.json")
    if [[ -n $approvals_store ]]; then
        git_projects "${gate[@]}" || exit 9
    fi
    if ! python3 "$root/v2/host/git_audit.py" "$public" "$work/repository.json" \
        "$audit" "$private/audit-candidate.json" --candidate "$draft/clean.git" "${approvals[@]}"; then
        fail "Новая копия не опубликована: аудит публикации не пройден. Отчёт: $private/audit-candidate.json"
    fi
    if (( ${#approvals[@]} )) || { [[ -n $approvals_store ]] && test -f "$private/visual-approvals.json"; }; then
        cmp -s -- "$work/visual-approvals.json" "$private/visual-approvals.json" ||
            fail 'Подтверждения визуальной проверки изменились. Повторите команду.'
    fi
    if test -f "$private/audit-rules.json"; then
        cmp -s -- "$audit" "$private/audit-rules.json" || fail 'Правила аудита изменились. Повторите команду.'
    else
        printf '{}\n' | cmp -s -- "$audit" - || fail 'Правила аудита изменились. Повторите команду.'
    fi
    if test -n "$filter"; then
        cmp -s -- "$filter" "$private/filter-rules.json" || fail 'Правила фильтрации изменились. Повторите команду.'
        touch "$draft/.filtered"
    fi
    old=
    if test -f "$public/current"; then read -r old < "$public/current"; fi
    current=${draft##*/}
    [[ $(stat -c %d "$draft") = "$(stat -c %d "$public")" ]] ||
        fail 'Для публикации приватный и публичный каталоги должны находиться на одной файловой системе.'
    if [[ -n $approvals_store ]]; then
        git_projects "${gate[@]}" --verify || exit 9
        if [[ -z $store && -f $work/projection.json ]]; then
            cp -- "$work/projection.json" "$private/projection-rebuild.json"
        fi
    fi
    mv -T -- "$draft" "$public/$current"
    pointer=$(mktemp "$public/.current.XXXXXXXXXX")
    printf '%s\n' "$current" > "$pointer"
    mv -T -- "$pointer" "$public/current"
    draft=
    pointer=
    if [[ -n $store ]]; then
        git_projects record "$store" ok --config "$work/repository.json" --approval "$work/projection.json" ||
            fail 'Копия опубликована, но не отмечена в каталоге. Повторите синхронизацию.'
    fi
    for view in "$public"/view-*; do
        [[ ${view##*/} =~ ^view-[a-zA-Z0-9]{10}$ ]] || continue
        if [[ ${view##*/} != "$current" && ( -n $filter || ${view##*/} != "$old" ) ]]; then rm -rf -- "$view"; fi
    done
    if [[ -n $store ]]; then return; fi
    printf '%s: очищенное зеркало обновлено на хосте.\n' "$VM_NAME"
    if test -z "$old"; then
        printf 'Для подключения выполните atrice git host-activate %s.\n' "$VM_NAME"
    fi
)

# host_git_projects_sync обновляет проекты каталога параллельно, не больше
# GIT_HOST_SYNC_JOBS одновременно. У каждого проекта своё хранилище, своя
# блокировка и свой тайм-аут обращения к upstream, поэтому зависший или
# отказавший upstream не задерживает и не затрагивает остальные. Временный
# сбой оставляет в обычном режиме последнюю копию только для чтения.
# При обязательной проверке и при отказе провайдера выдача закрывается.
host_git_projects_sync() (
    local listing id alias status failures=0 jobs pid
    local -A aliases=() stores=()
    listing=$(git_projects stores ${ALIAS:+--alias "$ALIAS"}) || fail 'Не удалось прочитать каталог Git-проектов.'
    if [[ ${1:-} != background ]]; then
        git_projects enable || fail 'Не удалось включить выдачу Git-проектов.'
    fi
    jobs=${GIT_HOST_SYNC_JOBS:-4}
    [[ $jobs =~ ^[1-9][0-9]?$ ]] || fail 'GIT_HOST_SYNC_JOBS задаёт число от 1 до 99.'
    report() {
        local alias=$1 id=$2 status=$3
        if (( status == 0 )); then
            printf '%s: проект %s обновлён.\n' "$VM_NAME" "$alias"
            return
        fi
        failures=$((failures + 1))
        case $status in
            3) printf '%s: проект %s снят с выдачи: провайдер подтвердил отказ в доступе.\n' "$VM_NAME" "$alias" >&2 ;;
            4)
                if test -f "$VM_STATE/git-host-public/projects/$id/.projection-required"; then
                    printf '%s: проект не обновлён. До следующей успешной проверки выдача закрыта.\n' "$VM_NAME" >&2
                else
                    printf '%s: проект %s не обновлён. Если есть последняя проверенная копия только для чтения, она доступна. Проверьте статус выдачи.\n' \
                        "$VM_NAME" "$alias" >&2
                fi ;;
            9)
                (
                    flock 9
                    git_projects record "$id" failed --reason projection
                ) 9>"$VM_STATE/git-host-private/projects/$id/publish.lock" || true
                printf '%s: проект не прошёл проверку проекции. Выдача закрыта.\n' "$VM_NAME" >&2 ;;
            *)
                (
                    flock 9
                    git_projects record "$id" failed --reason publish
                ) 9>"$VM_STATE/git-host-private/projects/$id/publish.lock" || true
                printf '%s: проект %s не обновлён: сбой публикации на хосте. Проверьте статус выдачи.\n' \
                    "$VM_NAME" "$alias" >&2
                ;;
        esac
    }
    collect() {
        local status=0 finished
        # Фоновые задания вместо «команда || status=$?»: в условии bash
        # отключает errexit во всём теле функции, и сбой шага публикации
        # остался бы незамеченным. В задании errexit действует как обычно.
        wait -n -p finished || status=$?
        report "${aliases[$finished]}" "${stores[$finished]}" "$status"
        unset "aliases[$finished]" "stores[$finished]"
    }
    while read -r id alias; do
        test -n "$id" || continue
        while (( ${#aliases[@]} >= jobs )); do collect; done
        host_git_sync_store "$VM_STATE/git-host-private/projects/$id/repository.json" \
            "$VM_STATE/git-host-private/projects/$id" "$VM_STATE/git-host-public/projects/$id" '' "$id" &
        pid=$!
        aliases[$pid]=$alias
        stores[$pid]=$id
    done <<<"$listing"
    while (( ${#aliases[@]} > 0 )); do collect; done
    (( failures == 0 )) || exit 1
)

# git_store_paths выбирает хранилище для пересборки: прежнее единственное
# зеркало или, при каталоге проектов, проект ALIAS. Печатает настройку,
# приватный и публичный каталоги и идентификатор хранилища (пусто — прежнее).
git_store_paths() {
    local store
    if git_projects_enabled; then
        test -n "${ALIAS:-}" || fail 'Укажите проект: ALIAS=p1.'
        store=$(git_projects store-of "$ALIAS") || exit 1
        [[ $store =~ ^[0-9a-f]{16}$ ]] || fail 'Проект недоступен.'
        printf '%s\n' "$VM_STATE/git-host-private/projects/$store/repository.json" \
            "$VM_STATE/git-host-private/projects/$store" "$VM_STATE/git-host-public/projects/$store" "$store"
    else
        test -f "$VM_STATE/git/repository.json" || fail 'Сначала назначьте репозиторий через atrice git.'
        printf '%s\n' "$VM_STATE/git/repository.json" "$VM_STATE/git-host-private" "$VM_STATE/git-host-public" ''
    fi
}

# Журнал переключения хранилища (пересборка и её откат) лежит в
# <private>/switch.journal. Строка пишется до действия, которое она описывает:
#   target VIEW     снимок, на который переключается указатель current;
#   move FROM TO    перенос каталога, откат — обратно;
#   created PATH    созданный файл, откат — удалить;
#   drop DIR        каталог этой операции, удаляется после отката, если в нём
#                   не осталось движка и снимков;
#   scratch DIR     черновик операции, удаляется всегда;
#   retire DIR      после переключения все прочие снимки переносятся сюда.
# Пока журнал есть, переключение не завершено. Точка фиксации — атомарная
# замена current: если current уже указывает на target, операция доводится
# (прочие снимки уходят в retire, журнал и черновик убираются), иначе все
# переносы откатываются в обратном порядке и движок снова соответствует
# выдаваемому снимку. Снимки при этом не удаляются.
git_switch_journal_move() {
    printf 'move\t%s\t%s\n' "$2" "$3" >> "$1"
    mv -T -- "$2" "$3"
}

# git_switch_recover разбирает журнал под блокировкой хранилища: из ловушки
# завершения операции или, после обрыва без ловушек (SIGKILL, сбой хоста),
# первой следующей командой этого хранилища. Код 1 — откат не удался, журнал
# оставлен для ручного разбора, ничего не удалено.
git_switch_recover() {
    local private=$1 public=$2 journal="$1/switch.journal" line kind from to target= current= ok=1 index view
    local -a lines
    test -f "$journal" || return 0
    mapfile -t lines < "$journal"
    for line in "${lines[@]}"; do
        if [[ $line == target$'\t'* ]]; then target=${line#target$'\t'}; fi
    done
    if test -f "$public/current"; then read -r current < "$public/current" || current=; fi
    if ! [[ -n $target && $current == "$target" ]]; then
        for (( index = ${#lines[@]} - 1; index >= 0; index-- )); do
            IFS=$'\t' read -r kind from to <<<"${lines[index]}"
            case $kind in
                move)
                    [[ $from == "$private/"* || $from == "$public/"* ]] &&
                        [[ $to == "$private/"* || $to == "$public/"* ]] || { ok=0; continue; }
                    if test -e "$to" && ! test -e "$from"; then
                        mv -T -- "$to" "$from" || ok=0
                    elif ! test -e "$from"; then
                        ok=0
                    fi
                    ;;
                created)
                    [[ $from == "$private/"* || $from == "$public/"* ]] || { ok=0; continue; }
                    rm -f -- "$from" || ok=0
                    ;;
            esac
        done
        if (( ! ok )); then
            printf 'Незавершённое переключение зеркала не откатилось. Журнал: %s.\n' "$journal" >&2
            return 1
        fi
    fi
    for line in "${lines[@]}"; do
        IFS=$'\t' read -r kind from to <<<"$line"
        [[ $from == "$private/"* ]] || continue
        case $kind in
            retire)
                [[ $current == "$target" ]] || continue
                for view in "$public"/view-*; do
                    [[ ${view##*/} =~ ^view-[a-zA-Z0-9]{10}$ && ${view##*/} != "$target" ]] || continue
                    mkdir -p -- "$from" && ! test -e "$from/${view##*/}" && mv -T -- "$view" "$from/${view##*/}" ||
                        printf 'Снимок %s остался в публичном каталоге: перенесите его в %s вручную.\n' \
                            "${view##*/}" "$from" >&2
                done
                ;;
            scratch) rm -rf -- "$from" ;;
            drop)
                if [[ $current != "$target" ]] && ! test -e "$from/engine" &&
                    ! compgen -G "$from/views/view-*" >/dev/null; then
                    rm -rf -- "$from"
                fi
                ;;
        esac
    done
    rm -f -- "$journal"
}

# git_switch_undo — ловушка завершения операции переключения: если журнал
# остался, а указатель не переключён на target, откатывает и печатает итог.
# Код 1 — откат не удался: журнал и все каталоги, на которые он ссылается
# (в том числе черновик), должны сохраниться для повторного восстановления.
# Без журнала (он ещё не создавался или операция завершена) — код 0.
git_switch_undo() {
    local current=
    test -f "$1/switch.journal" || return 0
    if test -f "$2/current"; then read -r current < "$2/current" || current=; fi
    git_switch_recover "$1" "$2" || return 1
    if [[ $current != "$3" ]]; then printf '%s\n' "$4" >&2; fi
}

# git_switch_exit — тело ловушки EXIT операции переключения. Черновик
# (необязательный третий аргумент после сообщения) удаляется только после
# успешного отката или если журнала не было; иначе он сохраняется, а код
# выхода остаётся ошибкой, даже если операция дошла до конца. В ловушке
# вызывается как «git_switch_exit $? ... || exit $?»: return в ловушке EXIT
# код выхода не меняет.
git_switch_exit() {
    local status=$1
    shift
    if git_switch_undo "$1" "$2" "$3" "$4"; then
        if [[ -n ${5:-} ]]; then rm -rf -- "$5"; fi
        return "$status"
    fi
    return $(( status ? status : 1 ))
}

# git_switch_guard выполняется в начале операции переключения: доводит или
# откатывает прежнюю и при выходе (в том числе по сигналу) откатывает свою.
git_switch_guard() {
    git_switch_recover "$1" "$2" || exit 1
    trap 'exit 129' HUP
    trap 'exit 130' INT
    trap 'exit 143' TERM
}

# host_git_rebuild пересобирает обезличенное зеркало хранилища с нуля: новый
# движок со своим секретом проецирует текущие ветки заново, поэтому SHA,
# старые снимки, ветки и коммиты прежнего зеркала гостю больше не выдаются.
# Новая копия публикуется только после аудита всех её веток и истории.
#
# Прежнее зеркало не удаляется: его движок, снимки и bundle всех опубликованных
# веток (в том числе коммитов гостя) переносятся в retired/<метка>. Откат —
# vm-git-host-rebuild-rollback. При обязательной проверке откат запрещён,
# выдача закрывается до успешной пересборки или синхронизации.
host_git_rebuild() (
    configured
    local -a paths
    mapfile -t paths < <(git_store_paths) || exit 1
    (( ${#paths[@]} == 4 )) || exit 1
    local config=${paths[0]} private=${paths[1]} public=${paths[2]} store=${paths[3]}
    local stamp stage retired old= new= pointer status=0 name journal="$private/switch.journal"
    local previous='Прежняя копия выдаётся без изменений.'
    local -a isolated_git=(env -i PATH="$PATH" GIT_CONFIG_NOSYSTEM=1 GIT_CONFIG_GLOBAL=/dev/null git)
    mkdir -p "$private" "$public"
    exec 9>"$private/publish.lock"
    flock 9
    git_switch_guard "$private" "$public"
    if [[ -n $store ]]; then git_projects materialize "$store" --begin-sync || fail 'Проект снят с назначения.'; fi
    if test -f "$public/.projection-required"; then previous='До успешной проверки выдача закрыта.'; fi
    test -f "$config" || fail 'Настройка хранилища не найдена.'
    stamp=$(date -u +%Y%m%dT%H%M%SZ)
    retired="$private/retired/$stamp"
    test ! -e "$retired" || fail 'Пересборка с этой меткой уже есть. Повторите через секунду.'
    stage=$(mktemp -d "$private/rebuild.XXXXXXXXXX")
    # Ловушка сначала откатывает незавершённое переключение этой пересборки.
    trap 'git_switch_exit $? "$private" "$public" "$new" \
        "Не удалось переключить выдачу на пересобранную копию. $previous" \
        "$stage" || exit $?' EXIT
    mkdir -p "$stage/private" "$stage/public"
    cp -- "$config" "$stage/private/repository.json"
    for name in filter-rules.json audit-rules.json filter-required ca.pem visual-approvals.json; do
        if test -f "$private/$name"; then cp -p -- "$private/$name" "$stage/private/$name"; fi
    done
    # Фоновое задание вместо «команда || status=$?»: в условии bash отключил
    # бы errexit во всём теле host_git_sync_store.
    host_git_sync_store "$stage/private/repository.json" "$stage/private" "$stage/public" locked '' "$store" >/dev/null &
    wait "$!" || status=$?
    if (( status != 0 )); then
        # Отчёт содержит только пути, строки и правила, без значений.
        if test -f "$stage/private/audit-candidate.json"; then
            cp -- "$stage/private/audit-candidate.json" "$private/audit-rebuild-candidate.json"
            fail "Пересборка не опубликована: аудит не пройден. Отчёт: $private/audit-rebuild-candidate.json. $previous"
        fi
        fail "Пересборка не опубликована (код $status). $previous"
    fi
    read -r new < "$stage/public/current"
    [[ $new =~ ^view-[a-zA-Z0-9]{10}$ ]] || fail 'Пересборка не дала снимка.'
    # Настройка и правила не должны были измениться за время пересборки.
    cmp -s -- "$config" "$stage/private/repository.json" || fail 'Настройка изменилась во время пересборки. Повторите.'
    for name in filter-rules.json audit-rules.json ca.pem visual-approvals.json; do
        if test -f "$private/$name" || test -f "$stage/private/$name"; then
            cmp -s -- "$private/$name" "$stage/private/$name" 2>/dev/null ||
                fail 'Правила изменились во время пересборки. Повторите.'
        fi
    done
    # С этой строки любой сбой откатывается по журналу; retired/<метка> этой
    # попытки удаляется, если прежний движок и снимки уже вернулись на место.
    printf 'target\t%s\nscratch\t%s\ndrop\t%s\nretire\t%s\n' "$new" "$stage" "$retired" "$retired/views" > "$journal"
    mkdir -p "$retired/views"
    cp -p -- "$stage/private/audit-candidate.json" "$retired/audit-rebuilt.json"
    if test -f "$stage/private/projection-rebuild.json"; then
        cp -- "$stage/private/projection-rebuild.json" "$retired/projection-rebuild.json"
    fi
    if test -f "$public/current"; then read -r old < "$public/current"; fi
    if [[ -n $old ]]; then
        [[ $old =~ ^view-[a-zA-Z0-9]{10}$ ]] || fail 'Указатель прежней копии повреждён.'
        # Всё, что было опубликовано, сохраняется отдельно от выдачи.
        "${isolated_git[@]}" -C "$public/$old/clean.git" bundle create -q "$retired/published.bundle" --all ||
            fail 'Не удалось сохранить прежнюю копию в bundle. Пересборка не опубликована.'
        printf '%s\n' "$old" > "$retired/previous-view"
    fi
    # Переключение: движок, снимок, затем атомарный указатель. Сбой любого
    # шага (в том числе записи и замены указателя) возвращает прежний движок
    # и снимок через ловушку завершения.
    if test -d "$private/engine"; then
        git_switch_journal_move "$journal" "$private/engine" "$retired/engine"
    fi
    git_switch_journal_move "$journal" "$stage/private/engine" "$private/engine"
    git_switch_journal_move "$journal" "$stage/public/$new" "$public/$new"
    if test -f "$private/filter-rules.json" && ! test -e "$private/filter-required"; then
        printf 'created\t%s\n' "$private/filter-required" >> "$journal"
        touch "$private/filter-required"
    fi
    pointer=$(mktemp "$public/.current.XXXXXXXXXX")
    printf 'created\t%s\n' "$pointer" >> "$journal"
    printf '%s\n' "$new" > "$pointer"
    mv -T -- "$pointer" "$public/current"
    # Зафиксировано: прежние снимки уходят в retired/<метка>/views.
    git_switch_recover "$private" "$public"
    if [[ -n $store ]]; then
        git_projects record "$store" ok --config "$config" --approval "$retired/projection-rebuild.json" ||
            fail 'Копия пересобрана, но не отмечена в каталоге. Повторите синхронизацию.'
    fi
    printf '%s: обезличенное зеркало пересобрано и опубликовано после аудита всей истории.\n' "$VM_NAME"
    if test -f "$public/.projection-required"; then
        printf 'Прежняя копия сохранена в %s. Возврат без проверки запрещён.\n' "$retired"
    else
        printf 'Прежняя копия сохранена: %s. Откат: vm-git-host-rebuild-rollback REBUILD=%s.\n' "$retired" "$stamp"
    fi
    printf 'SHA изменились: гостю нужен свежий клон; неопубликованные коммиты сохраните перед этим (git bundle).\n'
)

# host_git_rebuild_rollback возвращает зеркало, сохранённое пересборкой
# REBUILD (по умолчанию последней). Пересобранная копия тоже не удаляется:
# она переносится в retired/<метка>-rolled-back. Прежняя копия публикуется
# так, как была до пересборки, без нового аудита — это явное решение оператора.
host_git_rebuild_rollback() (
    configured
    local -a paths
    mapfile -t paths < <(git_store_paths) || exit 1
    (( ${#paths[@]} == 4 )) || exit 1
    local private=${paths[1]} public=${paths[2]} store=${paths[3]} stamp=${REBUILD:-} retired back old current pointer
    local journal="$private/switch.journal"
    exec 9>"$private/publish.lock"
    flock 9
    git_switch_guard "$private" "$public"
    if [[ -n $store ]]; then git_projects check-rollback "$store" || exit 1; fi
    if [[ -z $stamp ]]; then
        stamp=$(find "$private/retired" -mindepth 1 -maxdepth 1 -type d -regextype posix-extended \
            -regex '.*/[0-9]{8}T[0-9]{6}Z' -printf '%f\n' 2>/dev/null | sort | tail -n 1)
    fi
    [[ $stamp =~ ^[0-9]{8}T[0-9]{6}Z$ ]] || fail 'Сохранённой пересборки нет.'
    retired="$private/retired/$stamp"
    test -d "$retired/engine" && test -s "$retired/previous-view" || fail 'В сохранённой пересборке нет прежнего зеркала.'
    read -r old < "$retired/previous-view"
    [[ $old =~ ^view-[a-zA-Z0-9]{10}$ ]] && test -d "$retired/views/$old/clean.git" ||
        fail 'Прежний снимок не найден.'
    read -r current < "$public/current" || fail 'Текущий снимок не найден.'
    back="$private/retired/$stamp-rolled-back"
    test ! -e "$back" || fail 'Эта пересборка уже откатывалась.'
    trap 'git_switch_exit $? "$private" "$public" "$old" \
        "Откат пересборки не выполнен. Выдаётся пересобранная копия без изменений." || exit $?' EXIT
    printf 'target\t%s\ndrop\t%s\nretire\t%s\n' "$old" "$back" "$back/views" > "$journal"
    mkdir -p "$back/views"
    printf '%s\n' "$current" > "$back/previous-view"
    git_switch_journal_move "$journal" "$private/engine" "$back/engine"
    git_switch_journal_move "$journal" "$retired/engine" "$private/engine"
    git_switch_journal_move "$journal" "$retired/views/$old" "$public/$old"
    pointer=$(mktemp "$public/.current.XXXXXXXXXX")
    printf 'created\t%s\n' "$pointer" >> "$journal"
    printf '%s\n' "$old" > "$pointer"
    mv -T -- "$pointer" "$public/current"
    # Зафиксировано: пересобранный снимок уходит в <метка>-rolled-back/views.
    git_switch_recover "$private" "$public"
    if [[ -n $store ]]; then
        git_projects record "$store" ok --config "$private/repository.json" ||
            fail 'Прежняя копия восстановлена, но не отмечена в каталоге. Повторите синхронизацию.'
    fi
    printf '%s: восстановлена копия до пересборки %s. Пересобранная сохранена в %s.\n' "$VM_NAME" "$stamp" "$back"
)

host_git_background() (
    configured
    local unit interval=${GIT_HOST_SYNC_INTERVAL:-300}
    unit=$(systemd-escape --path --template='atrice-git@.service' "$VM_STATE") ||
        fail 'Не удалось определить имя службы Git.'
    if [[ $target = vm-git-host-background-stop ]]; then
        systemctl --user stop "$unit"
        return
    fi
    git_projects_enabled || fail 'Добавьте хотя бы один проект.'
    [[ $interval =~ ^[1-9][0-9]{1,4}$ ]] || fail 'Интервал синхронизации от 10 до 99999 секунд.'
    if [[ $target = vm-git-host-background || $target = vm-git-handoff ]]; then
        local job=vm-git-background-loop
        if [[ $target = vm-git-handoff ]]; then job=vm-git-handoff-worker; fi
        if git_writer_running; then fail 'Обработчик публикации этой ВМ уже запущен.'; fi
        systemd-run --user --collect --unit="$unit" --property=Type=exec \
            --setenv=VM="$VM_NAME" --setenv=V2_STATE_DIR="$state_root" --setenv=GIT_HOST_SYNC_INTERVAL="$interval" \
            --setenv=V2_PROJECT_PREFIX="$project_prefix" --setenv=PATH="$PATH" \
            /bin/bash "$root/v2/manage.sh" "$job"
        for (( attempt=0; attempt<50; attempt++ )); do
            systemctl --user is-active --quiet "$unit" || break
            git_writer_running && return 0
            sleep 0.1
        done
        fail 'Обработчик не запустился. Проверьте журнал пользовательской службы Git.'
    fi
    unset ALIAS
    host_git_worker background &
    local worker=$!
    while kill -0 "$worker" 2>/dev/null; do
        if ! test -f "$VM_STATE/git-host-private/projects-disabled"; then
            host_git_projects_sync background &
            wait "$!" || printf 'Не все зеркала обновлены. Проверьте статус проектов.\n' >&2
        fi
        sleep "$interval" &
        wait -n "$worker" "$!" || break
    done
    exit 1
)

host_git_worker() (
    configured
    local private="$VM_STATE/git-host-private" ipc="$VM_STATE/git-host-ipc"
    if git_projects_enabled; then
        # Один обработчик на ВМ принимает публикации всех проектов: проект
        # указан в запросе, и хост заново проверяет право записи в него.
        if [[ ${1:-} != background && ! -f $private/chat.json && ! -f $private/snapshots.json ]]; then git_projects has-writable || exit 1; fi
    else
        test -f "$VM_STATE/git-host-public/current" || fail 'Сначала обновите зеркало через atrice git host-sync.'
        GIT_MIRROR_CONFIG="$VM_STATE/git/repository.json" python3 "$root/v2/git-mirror.py" host-check-write
    fi
    mkdir -p "$private" "$ipc"
    exec 8>"$private/writer.lock"
    flock -n 8 || fail 'Публикация этой ВМ уже запущена.'
    export VM=$VM_NAME
    exec python3 "$root/v2/host/git-push-worker.py" "$ipc/publish.sock" "$private" "$root/v2/manage.sh"
)

host_git_receive() (
    local generation=$1 old=$2 new=$3 pack=$4 private="$VM_STATE/git-host-private"
    if git_projects_enabled; then fail 'Публикация без указания проекта не принимается.'; fi
    exec 9>"$private/publish.lock"
    flock 9
    host_git_receive_into "$VM_STATE/git/repository.json" "$private" "$VM_STATE/git-host-public" \
        "$generation" "$old" "$new" "$pack"
    # Как у проектов: запись в upstream подтверждена, сбой выдачи — код 5.
    local status=0
    host_git_sync locked &
    wait "$!" || status=$?
    if (( status != 0 )); then
        printf 'Изменения записаны в upstream, но новая копия не опубликована (код %s).\n' "$status" >&2
        exit 5
    fi
)

# host_git_receive_project принимает публикацию в проект каталога. Алиас
# пришёл от шлюза, поэтому право записи, назначение и поколение снимка хост
# проверяет сам под блокировкой хранилища этого проекта.
host_git_receive_project() (
    local generation=$1 old=$2 new=$3 pack=$4 alias=$5 store private public
    git_projects_enabled || fail 'Публикация в проект без каталога проектов не принимается.'
    if [[ $alias =~ ^snap-[a-f0-9]{16}$ ]]; then
        exec python3 "$root/v2/host/git_handoff.py" "$VM_STATE" "$alias" "$generation" "$old" "$new" "$pack" "${6:-}"
    fi
    if test -f "$VM_STATE/git-host-private/chat.json"; then
        chat_exchange stage "$alias" "$generation" "$old" "$new" "$pack" "${6:-work}"
        exit 10
    fi
    store=$(git_projects store-of "$alias") || fail 'Проект недоступен для публикации.'
    [[ $store =~ ^[0-9a-f]{16}$ ]] || fail 'Проект недоступен для публикации.'
    private="$VM_STATE/git-host-private/projects/$store"
    public="$VM_STATE/git-host-public/projects/$store"
    test -d "$private" || fail 'Проект недоступен для публикации.'
    exec 9>"$private/publish.lock"
    flock 9
    git_projects authorize-receive "$store" "$alias" || exit 1
    local status=0
    host_git_receive_into "$private/repository.json" "$private" "$public" "$generation" "$old" "$new" "$pack" "${6:-work}" ||
        status=$?
    if (( status == 3 )); then
        git_projects record "$store" revoked || true
        exit 3
    fi
    (( status == 0 )) || exit "$status"
    # Запись в upstream подтверждена. Сбой локальной выдачи после неё — код 5:
    # гость узнаёт, что изменения уже в upstream, а проект остаётся на
    # последней проверенной копии только для чтения (stale, publish) до
    # успешной синхронизации. Аудит выдачи не ослабляется. Фоновое задание
    # вместо «команда || status=$?»: в условии bash отключил бы errexit
    # во всём теле host_git_sync_store.
    host_git_sync_store "$private/repository.json" "$private" "$public" locked "$store" &
    wait "$!" || status=$?
    if (( status != 0 )); then
        # 3 и 4 host_git_sync_store уже отметил (отзыв, сбой upstream).
        if (( status != 3 && status != 4 )); then git_projects record "$store" failed --reason publish || true; fi
        printf 'Изменения записаны в upstream, но новая копия не опубликована (код %s).\n' "$status" >&2
        exit 5
    fi
)

# host_git_receive_into выполняет публикацию в одно хранилище под уже
# взятой блокировкой этого хранилища.
host_git_receive_into() {
    local config=$1 private=$2 public=$3 generation=$4 old=$5 new=$6 pack=$7 current filter= audit= ca=
    local store= approvals=
    git_switch_recover "$private" "$public" || exit 1
    if [[ $private == "$VM_STATE/git-host-private/projects/"* ]]; then
        store=${private##*/}
        if test -f "$private/visual-approvals.json"; then approvals="$private/visual-approvals.json"; fi
    fi
    read -r current < "$public/current" || fail 'Зеркало ожидает синхронизации.'
    test "$generation" = "$current" || fail 'Поколение зеркала изменилось.'
    if test -f "$private/filter-rules.json"; then
        filter="$private/filter-rules.json"
    elif test -f "$private/filter-required"; then
        fail 'Правила фильтрации отсутствуют.'
    fi
    if test -f "$private/audit-rules.json"; then audit="$private/audit-rules.json"; fi
    if test -f "$private/ca.pem"; then ca="$private/ca.pem"; fi
    env -u GIT_MIRROR_REMOTE -u GIT_MIRROR_UPSTREAM GIT_HOST_DIRECT=1 \
        GIT_HOST_CONTENT_POLICY="$filter" GIT_HOST_AUDIT_RULES="$audit" GIT_HOST_CA_FILE="$ca" \
        GIT_HOST_VISUAL_APPROVALS="$approvals" GIT_HOST_STORE="$store" GIT_HOST_BRANCH="${8:-work}" \
        GIT_MIRROR_ROOT="$private/engine" GIT_MIRROR_CONFIG="$config" \
        python3 "$root/v2/git-mirror.py" host-receive "$old" "$new" "$pack"
}

audit_git_publication() (
    local private="$VM_STATE/git-host-private" public="$VM_STATE/git-host-public" config store rules
    config="$VM_STATE/git/repository.json"
    if git_projects_enabled; then
        test -n "${ALIAS:-}" || fail 'Укажите проект: ALIAS=p1.'
        store=$(git_projects store-of "$ALIAS") || exit 1
        private="$private/projects/$store"
        public="$public/projects/$store"
    fi
    test -f "$public/current" || fail 'Сначала создайте зеркало через atrice git host-sync.'
    exec 9>"$private/publish.lock"
    flock 9
    git_switch_recover "$private" "$public" || exit 1
    test -f "$public/current" || fail 'Сначала создайте зеркало через atrice git host-sync.'
    rules="$private/audit-rules.json"
    if [[ -n ${store:-} ]]; then
        git_projects materialize "$store" || exit 1
        config="$private/repository.json"
    fi
    # Отчёт не создаёт файл правил: его появление изменило бы отпечаток снимка
    # проекта, а в прежнем режиме выглядело бы как изменение правил перед
    # переносом. Без файла действуют правила по умолчанию.
    if ! test -f "$rules"; then
        rules=$(mktemp "$private/.audit-rules.XXXXXX")
        trap 'rm -f -- "$rules"' EXIT
        printf '{}\n' > "$rules"
    fi
    local -a approvals=()
    if [[ -n ${store:-} ]] && test -f "$private/visual-approvals.json"; then
        approvals=(--approvals "$private/visual-approvals.json" --store "$store")
    fi
    python3 "$root/v2/host/git_audit.py" "$public" "$config" "$rules" "$private/audit-report.json" "${approvals[@]}"
)

host_git_activate() (
    configured
    test -d "$VM_STATE/git-host-private" || fail 'Сначала обновите зеркало через atrice git host-sync.'
    exec 9>"$VM_STATE/git-host-private/publish.lock"
    flock 9
    local proxy_image probe=--host-write
    if git_projects_enabled; then
        # Манифест пишется при каждом изменении каталога; шлюз без поддержки
        # проектов его не читает и не выдаёт ничего, поэтому образ проверяется.
        git_projects publish || fail 'Не удалось обновить манифест Git-проектов.'
        probe=--host-projects
        if git_projects list | grep -F '"branchRules":' >/dev/null; then probe=--host-branches; fi
        if test -f "$VM_STATE/git-host-private/chat.json"; then probe=--host-chat; fi
        if git_projects list | grep -F '"projectionGate": true' >/dev/null; then probe=--host-projection; fi
    else
        test -f "$VM_STATE/git-host-public/current" || fail 'Сначала обновите зеркало через atrice git host-sync.'
    fi
    proxy_image=$(compose config --images proxy)
    if ! docker run --rm --pull never --network none "$proxy_image" \
        node /opt/agent-docker/git-gateway.cjs "$probe"; then
        fail 'Обновите образ шлюза через vm-setup для поддержки настроенных зеркал хоста.'
    fi
    compose up -d --no-deps --no-build --pull never --force-recreate proxy
    host_git_proxy_active || fail 'Контейнер шлюза не подхватил зеркало хоста.'
    local id
    id=$(compose ps -q proxy)
    docker inspect --format '{{range .Mounts}}{{println .Destination .Source .RW}}{{end}}' "$id" |
        grep -Fxq "/host-git-ipc $VM_STATE/git-host-ipc false" ||
        fail 'Контейнер шлюза не подключил каталог публикации.'
    printf '%s: зеркало хоста подключено. Для записи запустите atrice git host-writer.\n' "$VM_NAME"
)

configure_git() (
    configured
    if git_projects_enabled; then
        fail 'Для этой ВМ подключены Git-проекты. Настройка ведётся на хосте: /settings → Git-шлюз.'
    fi
    mkdir -p "$VM_STATE/git-host-private"
    exec 9>"$VM_STATE/git-host-private/publish.lock"
    flock 9
    test ! -f "$VM_STATE/git-host-public/current" ||
        fail 'Сначала отключите зеркало хоста командой atrice git host-disable.'
    local provider origin repository mode branch writable read_aliases read_config
    git_settings
    require_gitlab_gateway
    write_git_config
)
setup_git() (
    local provider origin repository mode branch writable current update read_aliases read_config
    local saved_provider saved_origin saved_repository saved_writable saved_branch saved_reads
    if git_projects_enabled; then
        fail 'Для этой ВМ подключены Git-проекты. Настройка ведётся на хосте: /settings → Git-шлюз.'
    fi
    git_settings
    update="make vm-git VM=$VM_NAME REPO=$repository"
    if [[ $provider = gitlab ]]; then update+=" GIT_PROVIDER=gitlab GIT_URL=$origin"; fi
    if [[ $writable = true ]]; then update+=" GIT_WRITE=1 GIT_WRITE_BRANCH=$branch"; fi
    if test -n "$read_aliases"; then update+=" GIT_READ_BRANCHES=$read_aliases"; fi
    require_gitlab_gateway
    if ! test -e "$VM_STATE/git/repository.json"; then
        write_git_config create
        return
    fi
    if ! current=$(saved_git_settings) || ! parse_git_settings "$current"; then
        fail "Не удалось прочитать сохранённую настройку Git-шлюза $VM_NAME. Задайте её заново: $update"
    fi
    if [[ "$saved_provider $saved_origin $saved_repository $saved_writable $saved_branch $saved_reads" != \
        "$provider $origin $repository $writable $branch $read_aliases" ]]; then
        fail "Для $VM_NAME уже настроен Git-шлюз с другим провайдером, репозиторием или режимом записи. Сохранённая настройка не изменена. Чтобы заменить её, выполните: $update"
    fi
    printf 'Git-шлюз %s уже настроен для %s. Сохранённая настройка используется без изменений.\n' "$VM_NAME" "$repository"
)
build_image() {
    local source_hash existing proxy
    source_hash=$(find v2 -maxdepth 1 -type f -print0 | sort -z | xargs -0 sha256sum | sha256sum | cut -d' ' -f1)
    existing=$(docker image inspect --format '{{index .Config.Labels "agent-docker-v2.source"}}' "$image" 2>/dev/null || true)
    if [[ $existing == "$source_hash" ]]; then return; fi
    proxy=$(cat "$VM_STATE/upstream")
    if ! HTTP_PROXY=$proxy HTTPS_PROXY=$proxy http_proxy=$proxy https_proxy=$proxy NO_PROXY= no_proxy= DOCKER_BUILDKIT=0 \
        docker build --pull=false --build-arg HTTP_PROXY --build-arg HTTPS_PROXY \
        --build-arg http_proxy --build-arg https_proxy --build-arg NO_PROXY --build-arg no_proxy \
        --label "agent-docker-v2.source=$source_hash" -t "$image" "$root/v2"; then
        fail 'Образ зависимостей не собрался через прокси.'
    fi
}
prepare_base() {
    local proxy
    proxy=$(cat "$VM_STATE/upstream")
    docker volume create "$V2_BASE_VOLUME" >/dev/null
    HTTP_PROXY=$proxy HTTPS_PROXY=$proxy http_proxy=$proxy https_proxy=$proxy NO_PROXY= no_proxy= \
        docker run --rm --pull never \
        --env HTTP_PROXY --env HTTPS_PROXY --env http_proxy --env https_proxy --env NO_PROXY --env no_proxy \
        --mount "type=volume,src=$V2_BASE_VOLUME,dst=/images" "$image" bash /opt/agent-docker/prepare-base.sh
}
vm_running() { test -n "$(compose ps -q vm)"; }
stop_guest() {
    if vm_running; then
        # Явный возврат вместо errexit: внутри условия errexit отключается,
        # и отказ выключения иначе остался бы незамеченным.
        compose exec -T vm python3 /opt/agent-docker/poweroff.py || return 1
        timeout 50 docker wait "$(compose ps -a -q vm)" >/dev/null ||
            fail 'Гость не завершил штатную остановку.'
    fi
}
start_guest() (
    local services_lock
    exec {services_lock}>"$VM_STATE/services.lock"
    flock -n "$services_lock" || fail "Идёт обслуживание $VM_NAME."
    if vm_running; then
        compose up -d --pull never --no-build --no-recreate
    else
        compose up -d --pull never --no-build
    fi
)
# open_console открывает консоль гостя и прибирает её за собой.
#
# Закрытый хостовый терминал изнутри гостя не виден: docker exec с tty
# оставляет мастер pty открытым на стороне демона, никакого события в гостя не
# приходит, и console.py остаётся висеть, держа /guest/console.lock. Следующий
# вход получал «Консоль этого гостя уже открыта», и освобождал блокировку
# только оператор вручную. Знает об уходе клиента хост, поэтому он же об этом
# и сообщает: каждому входу выдаётся токен, а ловушка на HUP, TERM и выходе
# просит гостя освободить консоль ровно с этим токеном.
#
# Освобождение избирательное и тихое: чужую или новую консоль оно не трогает,
# потому что токен не совпадёт, а при свободной блокировке не делает ничего.
# Гостю при этом не отправляется ни один байт, поэтому запущенный агент и
# сессии tmux продолжают работать — закрытие клиента их не касается.
# Сброс приватных режимов терминала хоста: мышь, скобочная вставка и
# альтернативный экран. Нужен на случай, когда консоль в контейнере не успела
# сбросить их сама — например её прервали вместе с docker exec. В гостя не
# уходит ничего, и при выводе не в терминал не пишется вовсе.
reset_terminal() {
    test -t 1 || return 0
    printf '\033[?1000l\033[?1001l\033[?1002l\033[?1003l\033[?1005l\033[?1006l\033[?1015l\033[?1016l\033[?2004l\033[?1049l'
}

open_console() {
    local sample token
    # Токен берётся без конвейера. Привычное tr -dc ... | head -c 32 под
    # set -euo pipefail обрывает tr сигналом SIGPIPE, конвейер отдаёт 141, и
    # errexit заканчивал цель до запуска консоли: вход в гостя не открывался
    # вовсе. od читает ровно 16 байт сам, а лишние символы снимает подстановка.
    sample=$(LC_ALL=C od -An -vtx1 -N16 /dev/urandom)
    token=${sample//[^0-9a-f]/}
    test ${#token} -eq 32 || fail 'Не удалось получить токен консоли.'
    trap "compose exec -T vm python3 /opt/agent-docker/console.py --release '' $token || true
        reset_terminal" HUP TERM EXIT
    # MOUSE=off оставляет мышь терминалу хоста: включения отслеживания
    # снимаются из потока, и обычное выделение текста работает.
    compose exec -e AGENT_DOCKER_CONSOLE_TOKEN="$token" \
        -e AGENT_DOCKER_CONSOLE_MOUSE="${MOUSE:-app}" vm \
        python3 /opt/agent-docker/console.py "$1" "${PROJECT:-}" "${RESUME:-}"
}
preparation_ready() {
    compose exec -T vm sh -c 'grep -aFq AGENT_DOCKER_READY /guest/console.log' >/dev/null 2>&1
}
preparation_failed() {
    compose exec -T vm sh -c 'grep -aEq "установка отменена|agent-docker-prepare[.]service: Failed|Job for agent-docker-prepare[.]service failed|AGENT_DOCKER_PREPARE_FAILED" /guest/console.log' >/dev/null 2>&1
}
wait_ready() {
    local attempt
    for attempt in $(seq 1 600); do
        if test -z "$(compose ps -q vm)"; then
            compose logs --tail 25 vm >&2 || true
            fail "$VM_NAME остановилась при загрузке."
        fi
        if preparation_ready; then
            printf '%s готов.\n' "$VM_NAME"
            return
        fi
        if preparation_failed; then
            break
        fi
        if (( attempt == 150 )) && ! compose exec -T vm grep -aFq AGENT_DOCKER_INSTALLING /guest/console.log; then
            break
        fi
        sleep 2
    done
    compose exec -T vm tail -35 /guest/console.log >&2 || true
    fail "Подготовка $VM_NAME не завершилась. Повторите make vm-setup после устранения ошибки."
}
chat_exchange() (
    local action=$1 alias=$2 store private volume= filter= audit= ca= visual=
    shift 2
    [[ $alias =~ ^repo-[0-9]{2,9}$ ]] || fail 'Неверное назначение.'
    store=$(git_projects store-of "$alias")
    [[ $store =~ ^[0-9a-f]{16}$ ]] || fail 'Нет назначения.'
    private="$VM_STATE/git-host-private/projects/$store"
    exec 9>"$private/publish.lock"
    flock 9
    if [[ $action != decline && ( $action != show || -n ${1:-} ) ]]; then
        volume=$(chat_volume) || fail 'ВМ недоступна.'
    fi
    if test -f "$private/filter-rules.json"; then filter="$private/filter-rules.json"; fi
    if test -f "$private/audit-rules.json"; then audit="$private/audit-rules.json"; fi
    if test -f "$private/ca.pem"; then ca="$private/ca.pem"; fi
    if test -f "$private/visual-approvals.json"; then visual="$private/visual-approvals.json"; fi
    env -u GIT_MIRROR_REMOTE -u GIT_MIRROR_UPSTREAM GIT_HOST_DIRECT=1 CHAT_VOLUME="$volume" \
        GIT_HOST_CONTENT_POLICY="$filter" GIT_HOST_AUDIT_RULES="$audit" GIT_HOST_CA_FILE="$ca" \
        GIT_HOST_VISUAL_APPROVALS="$visual" GIT_HOST_STORE="$store" \
        GIT_MIRROR_ROOT="$private/engine" GIT_MIRROR_CONFIG="$private/repository.json" \
        python3 "$root/v2/host/chat_exchange.py" "$VM_STATE" "$store" "$alias" "$action" "$@"
    if [[ $action == approve ]]; then
        host_git_sync_store "$private/repository.json" "$private" "$VM_STATE/git-host-public/projects/$store" locked "$store"
    fi
)
chat_volume() {
    local id volume created
    id=$(compose ps -q vm) && test -n "$id" || return 1
    volume=$(docker inspect --format '{{range .Mounts}}{{if eq .Destination "/guest"}}{{.Name}}{{end}}{{end}}' "$id") || return 1
    [[ $volume == "${project_prefix}-${VM_NAME}_guest" ]] || return 1
    created=$(docker volume inspect --format '{{.CreatedAt}}' "$volume") && test -n "$created" || return 1
    printf '%s@%s\n' "$volume" "$created"
}
chat_git() {
    local action=$1 conversation=$2 instance= check=git-check response
    [[ $conversation =~ ^[0-9a-f]{8}(-[0-9a-f]{4}){3}-[0-9a-f]{12}$ ]] || fail 'Неверный диалог.'
    case "$action" in
        initialize|apply)
            instance=$(chat_volume) && test -n "$instance" && test "$instance" = "$(cat "$VM_STATE/chat-volume")" ||
                fail 'Том не подтверждён. Нужна запущенная чистая ВМ, созданная в этой версии Atrice.'
            if [[ $action == initialize ]]; then check=git-initial; fi
            response=$(printf '{"conversation":"%s","action":"%s"}' "$conversation" "$check" |
                (cd v2 && python3 -EsB -m taskd.dialog "$VM_NAME")) ||
                fail 'Не удалось проверить состояние ВМ.'
            python3 -c 'import json,sys; data=json.load(sys.stdin); sys.exit(0 if data=={"state":"isolated"} else "Для выдачи нужна свободная выделенная ВМ без других чатов и обновлённая служба задач.")' <<<"$response" ;;
        show|approve|decline)
            chat_exchange "$action" "${3:?}" "${4:-}" "$conversation"
            if [[ $action != show ]]; then printf '{}\n'; fi
            return ;;
        list|preview|remove|revoke) ;;
        *) fail 'Неизвестная операция Git в чате.' ;;
    esac
    python3 "$root/v2/host/chat_git.py" "$VM_STATE" "$action" "$conversation" "$instance"
}
setup() {
    local fresh_chat= volumes
    test -c /dev/kvm || fail 'Docker-хосту нужен /dev/kvm.'
    load_config
    if ! test -f "$VM_STATE/resources"; then
        local avail available_ram
        if volumes=$(docker volume ls -q) && ! grep -Fxq "${project_prefix}-${VM_NAME}_guest" <<<"$volumes"; then
            fresh_chat=1
        fi
        avail=$(df -P -k "$state_root" | awk 'NR==2 {print $4}')
        (( avail >= 5 * 1024 * 1024 )) || fail 'Для подготовки освободите не менее 5 ГиБ на разделе с VM.'
        available_ram=$(awk '$1=="MemAvailable:" {print int($2 / 1024)}' /proc/meminfo)
        (( available_ram >= VM_CONFIG_RAM && VM_CONFIG_VCPU <= $(nproc) )) ||
            fail 'Доступных CPU или RAM недостаточно для выбранных настроек гостя.'
    fi
    if test -f "$VM_STATE/upstream"; then
        ensure_base_image "$VM_STATE/upstream"
        verify_proxy "$VM_STATE/upstream"
    else
        configure_proxy
    fi
    docker run --rm --pull never --network none --cap-drop ALL --device /dev/kvm:/dev/kvm:rw \
        "$base_image" node -e 'require("node:fs").closeSync(require("node:fs").openSync("/dev/kvm", "r+"))' ||
        fail 'Docker не может открыть /dev/kvm.'
    if ! test -f "$VM_STATE/resources"; then
        printf '%s %s %s\n' "$VM_CONFIG_VCPU" "$VM_CONFIG_RAM" "$VM_CONFIG_DISK" > "$VM_STATE/resources"
    fi
    cp -n v2/allowed-domains.example "$VM_STATE/allowed-domains"
    chmod 0644 "$VM_STATE/allowed-domains"
    build_image
    if test -n "${REPO:-}"; then setup_git; fi
    prepare_base
    if vm_running && ! preparation_ready && preparation_failed; then
        stop_guest
    fi
    start_guest
    wait_ready
    if [[ -n $fresh_chat && -z ${REPO:-} ]] && volume=$(chat_volume); then
        printf '%s\n' "$volume" > "$VM_STATE/chat-volume"
    fi
    rm -f -- "$VM_STATE/removed"
}
show_logs() {
    local tail=${LOG_TAIL:-50} service=${LOG_SERVICE:-}
    local -a arguments=(logs --no-color)
    [[ $tail = all || $tail =~ ^(0|[1-9][0-9]{0,5})$ ]] || fail 'LOG_TAIL принимает число или all.'
    arguments+=(--tail "$tail")
    case $service in
        '') ;;
        vm|proxy) ;;
        *) fail 'LOG_SERVICE принимает vm или proxy.' ;;
    esac
    if [[ ${LOG_FOLLOW:-0} = 1 ]]; then arguments+=(--follow); fi
    if test -n "$service"; then arguments+=("$service"); fi
    compose "${arguments[@]}"
}
show_profile() {
    vm_running || fail "$VM_NAME не запущена. Профиль читается из работающего гостя: make vm-up VM=$VM_NAME"
    compose exec -T vm cat /guest/profile.json
}
remove_guest() {
    # Проверка до первого вызова compose: он создаёт каталоги состояния и
    # после него несуществующий гость выглядел бы настроенным.
    test "$VM_STATE" = "$state_root/$VM_NAME" || fail 'Каталог состояния VM не распознан.'
    test -d "$VM_STATE" || fail "$VM_NAME не найдена: каталог состояния отсутствует."
    exec 9>"$VM_STATE/services.lock"
    flock -n 9 || fail "Идёт запуск или обслуживание $VM_NAME."
    if ! (stop_guest); then
        printf 'Штатное выключение %s не завершилось, контейнеры останавливаются принудительно.\n' "$VM_NAME" >&2
    fi
    if [[ ${DISK_KEEP:-1} = 0 ]]; then
        compose down --volumes --remove-orphans
        rm -rf -- "$VM_STATE"
        printf '%s удалена вместе с диском и настройками.\n' "$VM_NAME"
    else
        compose down --remove-orphans
        # Запись об открытой сессии описывает гостя, которого больше нет.
        rm -f -- "$VM_STATE/session"
        touch "$VM_STATE/removed"
        printf '%s убрана из списка. Диск и настройки сохранены. Вернуть: atrice setup %s\n' "$VM_NAME" "$VM_NAME"
    fi
}
configured() {
    test -f "$VM_STATE/resources" && test -f "$VM_STATE/upstream" ||
        fail "Сначала выполните make vm-setup VM=$VM_NAME."
    load_config
}

if [[ $target = vm-chat-snapshot ]]; then
    set_name "${VM:?}"
    configured
    if [[ $2 = connect ]]; then
        test -f "$VM_STATE/git-host-private/snapshots.json" || fail 'Сначала создайте снимок.'
        host_git_proxy_active || host_git_activate >&2
        if ! git_writer_running; then
            target=vm-git-handoff
            host_git_background >&2 || fail 'Снимок доступен для чтения. Не удалось запустить локальный обработчик Git.'
        fi
        echo '{}'
        exit
    fi
    if [[ $2 = status ]]; then
        host_git_proxy_active && echo 'Зеркало подключено.' || echo 'Зеркало не подключено.'
        git_writer_running && echo 'Обработчик запущен.' || echo 'Для обмена запустите обработчик в /settings, Git-шлюз, Проекты, Tab, Запустить в фоне.'
        exit
    fi
    exec python3 "$root/v2/host/git_snapshot.py" "$VM_STATE" "${2:?}"
fi
if [[ $target = vm-chat-review ]]; then
    set_name "${VM:?}"
    configured
    instance=$(chat_volume) || fail 'ВМ недоступна.'
    shift
    exec python3 "$root/v2/host/forge_cli.py" "$VM_STATE" "$instance" "$@"
fi
if [[ $target = vm-chat-git ]]; then
    set_name "${VM:?}"
    configured
    chat_git "${2:?}" "${3:?}" "${4:-}" "${5:-}"
    exit
fi
if [[ $target = vm-git-audit ]]; then
    test -n "${VM:-}" || fail 'Укажите ВМ явно.'
    set_name "$VM"
    audit_git_publication
    exit
fi

if [[ $target = vm-git-host-receive ]]; then
    set_name "${VM:?}"
    if [[ $# = 5 && $2 = projection-access ]]; then
        git_projects projection-access "$3" "$4" "$5"
        exit
    fi
    if [[ ${ATRICE_HANDOFF_ONLY:-} = 1 && $2 != access && ! ${6:-} =~ ^snap-[a-f0-9]{16}$ ]]; then
        fail 'Обработчик обмена не принимает публикации в upstream.'
    fi
    if [[ $# = 4 && $2 = access ]]; then
        chat_exchange access "$3" "$4"
    elif [[ $# = 6 || $# = 7 ]]; then
        [[ $6 =~ ^[a-z]([a-z0-9-]{0,30}[a-z0-9])?$ ]] || fail 'Некорректный запрос публикации.'
        host_git_receive_project "$2" "$3" "$4" "$5" "$6" "${7:-work}"
    else
        test "$#" -eq 5 || fail 'Некорректный запрос публикации.'
        host_git_receive "$2" "$3" "$4" "$5"
    fi
    exit
fi

# Контракт настроек Git-проектов для /settings → Git-шлюз. Docker не нужен:
# каталог и манифест живут в каталоге состояния ВМ на хосте. Токен приходит
# через GIT_TOKEN_FD и передаётся каталогу отдельным дескриптором.
if [[ $target = vm-git-projects ]]; then
    test -n "${VM:-}" || fail 'Укажите ВМ явно.'
    set_name "$VM"
    configured
    shift
    case ${1:-} in
        list) if git_writer_running; then set -- "$@" --writer-running; fi ;;
        review)
            test "$#" -eq 3 || fail 'Укажите алиас и гостевую ветку.'
            exec python3 "$root/v2/host/git_review.py" "$VM_STATE" "$2" "$3" ;;
        add|update|remove|rules|ca|status|rollback|visual) ;;
        migrate) git_projects_migration_ready ;;
        *) fail 'Команды: list, add, update ALIAS, remove ALIAS, rules ALIAS filter|audit|replace, review ALIAS BRANCH, ca ALIAS set|clear, visual ALIAS list|approve|revoke|extract, status, migrate, rollback.' ;;
    esac
    if [[ ( $1 = add || $1 = update ) && -n ${GIT_TOKEN_FD:-} ]]; then
        git_projects "$@" --token-fd 3 3< <(printf '%s\n' "$git_token")
    else
        git_projects "$@"
    fi
    exit
fi

ensure_docker
set_name "${VM:-vm-01}"
case "$target" in
    vm-setup|init-claude) setup ;;
    vm-git) configure_git ;;
    vm-git-host-sync|vm-git-projects-sync) host_git_sync ;;
    vm-git-host-writer) host_git_worker ;;
    vm-git-handoff-worker) export ATRICE_HANDOFF_ONLY=1; host_git_worker background ;;
    vm-git-host-background|vm-git-host-background-stop|vm-git-background-loop) host_git_background ;;
    vm-git-host-rebuild|vm-git-host-rebuild-rollback)
        test -n "${VM:-}" || fail 'Укажите ВМ явно.'
        if [[ $target = vm-git-host-rebuild ]]; then host_git_rebuild; else host_git_rebuild_rollback; fi
        ;;
    vm-git-host-activate) host_git_activate ;;
    vm-git-host-disable)
        test -n "${VM:-}" || fail 'Укажите ВМ явно.'
        if git_projects_enabled; then
            # Пустой манифест сразу снимает с выдачи все алиасы, а шлюз
            # остаётся в режиме зеркал хоста: прямого режима у проектов нет.
            git_projects disable || fail 'Не удалось снять Git-проекты с выдачи.'
            printf 'Все Git-проекты сняты с выдачи. Вернуть: atrice git host-sync %s.\n' "$VM_NAME"
            exit
        fi
        if test -d "$VM_STATE/git-host-private"; then
            (
                flock 9
                git_switch_recover "$VM_STATE/git-host-private" "$VM_STATE/git-host-public" || exit 1
                rm -f -- "$VM_STATE/git-host-public/current"
            ) 9>"$VM_STATE/git-host-private/publish.lock"
        fi
        if test -f "$VM_STATE/git-host-private/filter-required"; then
            printf 'Зеркало отключено. Для восстановления обновите его с действующими правилами фильтрации.\n'
        else
            printf 'Зеркало хоста отключено. Настройка вступит в силу после пересоздания контейнера шлюза.\n'
        fi
        ;;
    vm-git-status) git_status ;;
    vm-proxy) replace_proxy ;;
    vm-proxy-check) check_proxy ;;
    vm-list)
        for profile in "$state_root"/vm-*; do
            test -d "$profile" && ! test -f "$profile/removed" || continue
            name=${profile##*/}
            running=$(docker ps --filter "label=com.docker.compose.project=$project_prefix-$name" \
              --filter label=com.docker.compose.service=vm --format '{{.Status}}')
            printf '%s\t%s\n' "$name" "${running:-остановлена}"
        done
        ;;
    vm-up)
        if test -n "${VM:-}"; then
            configured
            verify_proxy "$VM_STATE/upstream"
            start_guest
            rm -f -- "$VM_STATE/removed"
        else
            limit=${VM_COUNT:-$(value VM_COUNT)}
            positive "$limit" && (( limit <= 254 )) || fail 'VM_COUNT должен быть от 1 до 254.'
            for ((index=1; index<=limit; index++)); do
                printf -v name 'vm-%02d' "$index"
                set_name "$name"
                if test -f "$VM_STATE/removed"; then continue; fi
                if test -f "$VM_STATE/resources" && test -f "$VM_STATE/upstream"; then
                    load_config
                    if verify_proxy "$VM_STATE/upstream"; then start_guest; fi
                else
                    printf '%s пропущена. Сначала выполните make vm-setup VM=%s.\n' "$name" "$name"
                fi
            done
        fi
        ;;
    vm-export|vm-import)
        source v2/portable.sh
        portable_vm
        ;;
    vm-update-services)
        test -n "${VM:-}" || fail "Укажите ВМ явно."
        configured
        exec 9>"$VM_STATE/services.lock"
        flock -n 9 || fail "Идёт запуск или обслуживание $VM_NAME."
        running=$(compose ps -q vm) || fail "Не удалось проверить состояние $VM_NAME."
        test -z "$running" || fail "Сначала штатно остановите $VM_NAME. Остановка завершит все сессии tmux."
        volumes=$(service_volumes) || fail "Не удалось определить тома /guest и /images для $VM_NAME в Compose."
        read -r guest_volume base_volume <<< "$volumes"
        bash v2/update-services.sh "$image" "$guest_volume" "$base_volume"
        ;;
    vm-stop)
        configured
        stop_guest
        compose stop proxy
        ;;
    vm-logs)
        configured
        show_logs
        ;;
    vm-profile)
        configured
        show_profile
        ;;
    vm-remove)
        test -n "${VM:-}" || fail 'Укажите гостя явно: make vm-remove VM=vm-02.'
        # Бюджет не проверяется: при удалении значения нужны только для
        # подстановки в compose.yaml, а сохранённые ресурсы могут быть
        # несовместимы с окружением или повреждены незавершённой настройкой.
        export VM_CONFIG_VCPU=1 VM_CONFIG_RAM=512 VM_CONFIG_DISK=4
        remove_guest
        ;;
    vm-sessions)
        configured
        # Канал сессий только читает список и не касается пользовательской
        # консоли, поэтому гостя здесь не поднимаем: у остановленного живых
        # сессий нет по определению.
        vm_running || fail "$VM_NAME остановлена: живых сессий нет."
        compose exec -T vm python3 /opt/agent-docker/sessions.py sessions
        ;;
    vm-sessions-check)
        configured
        # Диагностика подключения: одно состояние на выходе, в JSON. Она
        # ничего не запускает, в пользовательскую консоль не пишет и не
        # падает на старом образе — показать состояние должен список на
        # хосте, а не отказ. Состояние самого гостя хост знает сам, поэтому
        # у остановленного диагностика не запрашивается.
        vm_running || fail "$VM_NAME остановлена: диагностика канала ей не нужна."
        compose exec -T vm python3 /opt/agent-docker/sessions.py diagnose
        ;;
    vm-session-open)
        configured
        test -n "${RESUME:-}" ||
            fail "Укажите живую сессию: RESUME=<имя> VM=$VM_NAME bash v2/manage.sh vm-session-open."
        # Подключение к уже существующей сессии ничего не поднимает и никого не
        # запускает: у остановленной ВМ живых сессий нет по определению, а
        # поднимать её ради attach нельзя — просили сессию, а не нового агента.
        # Поэтому здесь нет ни start_guest, ни wait_ready.
        vm_running || fail "$VM_NAME остановлена: живых сессий в ней нет."
        open_console "$target"
        ;;
    vm-task-relay)
        configured
        # Канал сервиса задач (v2/taskd) к гостевой службе прямого входа: байты
        # stdin -> /guest/session.sock -> stdout, без разбора. Кадры, проверки и
        # операции строит хост; в контейнере только перекладка байтов, в госте —
        # фиксированные операции task-* (см. session-responder.py). Образ
        # контейнера и гостя не меняется, перезапуск ВМ не нужен. Порт один:
        # пока к нему подключён интерактивный прямой вход, канал ждёт, и хост
        # отказывается по своему сроку, ничего не отправив, кроме ping.
        vm_running || fail "$VM_NAME остановлена: поручения доставляются только в работающую."
        compose exec -T vm python3 -I -c '
import os, select, socket, sys
link = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
link.settimeout(5)
link.connect("/guest/session.sock")
link.settimeout(None)
while True:
    ready = select.select([link, 0], [], [], 120)[0]
    if not ready:
        break
    if 0 in ready:
        chunk = os.read(0, 65536)
        if not chunk:
            # Хост закрывает stdin, только получив ответ: порт освобождается сразу.
            break
        link.sendall(chunk)
    if link in ready:
        chunk = link.recv(65536)
        if not chunk:
            break
        os.write(1, chunk)
'
        ;;
    vm-session-direct-check)
        configured
        # Читающая проверка прямого пути: ready — служба отвечает, silent —
        # порт есть, а службы в госте нет, absent — порта нет вовсе (гость
        # запущен прежней сборкой). Ни консоли, ни канала списка не касается.
        vm_running || fail "$VM_NAME остановлена: прямого пути в её сессии нет."
        compose exec -T vm python3 /opt/agent-docker/session.py probe
        ;;
    vm-sessions-history)
        configured
        # История разговоров Claude из гостя: идентификатор, каталог, время,
        # статус и имя от пользователя, без содержимого. Читающая, как и
        # диагностика: на любом состоянии отвечает одной строкой JSON.
        vm_running || fail "$VM_NAME остановлена: история читается из запущенного гостя."
        compose exec -T vm python3 /opt/agent-docker/sessions.py history "${HISTORY_CURSOR:-}"
        ;;
    vm-session-resume)
        configured
        # Возобновление завершённого разговора прямым путём: claude --resume с
        # точным идентификатором в его рабочем каталоге. Имя сессии tmux
        # выводится из идентификатора, поэтому повторный запуск подключается к
        # уже возобновлённой сессии. Живой ли разговор, проверяет гость.
        vm_running || fail "$VM_NAME остановлена: возобновить разговор можно в запущенной ВМ."
        [[ ${CONVERSATION:-} =~ ^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$ ]] ||
            fail "Укажите разговор: CONVERSATION=<идентификатор> CONVERSATION_DIR=<каталог> VM=$VM_NAME bash v2/manage.sh vm-session-resume."
        [[ ${CONVERSATION_DIR:-} = /* ]] || fail 'CONVERSATION_DIR должен быть абсолютным путём из истории гостя.'
        RESUME="resume-$CONVERSATION"
        sample=$(LC_ALL=C od -An -vtx1 -N16 /dev/urandom)
        token=${sample//[^0-9a-f]/}
        test ${#token} -eq 32 || fail 'Не удалось получить токен входа в сессию.'
        trap "compose exec -T vm python3 /opt/agent-docker/session.py --release '' $token || true
            reset_terminal" HUP TERM EXIT
        compose exec -e AGENT_DOCKER_SESSION_TIMEOUT="${SESSION_TIMEOUT:-5}" \
            -e AGENT_DOCKER_CONSOLE_MOUSE="${MOUSE:-app}" \
            -e AGENT_DOCKER_SESSION_TOKEN="$token" vm \
            python3 /opt/agent-docker/session.py open '' "$RESUME" "$CONVERSATION" "$CONVERSATION_DIR"
        ;;
    vm-session-direct|vm-session-new)
        configured
        # Прямой вход в управляемую сессию: отдельный порт virtio-serial и
        # собственный клиент tmux в госте. Serial-консоль не затрагивается
        # вовсе, её блокировка не берётся, поэтому вход работает и при занятой
        # оболочке. Гостя цель не поднимает: сессии живут только в работающем.
        vm_running || fail "$VM_NAME остановлена: живых сессий в ней нет."
        if test "$target" = vm-session-new && test -z "${RESUME:-}"; then
            # Имя уникально и берётся без конвейера: tr -dc ... | head -c под
            # set -euo pipefail обрывается SIGPIPE и заканчивает цель.
            sample=$(LC_ALL=C od -An -vtx1 -N8 /dev/urandom)
            suffix=${sample//[^0-9a-f]/}
            test ${#suffix} -eq 16 || fail 'Не удалось получить имя новой сессии.'
            RESUME="claude-$suffix"
            printf 'Новая сессия: %s\n' "$RESUME"
        fi
        test -n "${RESUME:-}" ||
            fail "Укажите сессию: RESUME=<имя> VM=$VM_NAME bash v2/manage.sh vm-session-direct."
        # Имя и идентификатор новой сессии необязательны и уходят гостю только
        # при создании: там их получают claude --name и --session-id.
        if test "$target" = vm-session-new; then
            if test -n "${SESSION_ID:-}" &&
                ! [[ $SESSION_ID =~ ^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$ ]]; then
                fail 'SESSION_ID должен быть UUID.'
            fi
            # Длину проверяют CLI и гость: в C-локали bash считал бы байты.
            if [[ ${SESSION_TITLE:-} =~ [[:cntrl:]] ]]; then
                fail 'Имя сессии должно состоять из печатных символов.'
            fi
        else
            SESSION_ID= SESSION_TITLE=
        fi
        direct=(open '' "$RESUME")
        if test "$target" = vm-session-direct && test -n "${CONVERSATION:-}"; then
            direct=(owned '' "$RESUME" "$CONVERSATION")
        fi
        # Токен этого входа — тем же способом без конвейера, что и у консоли.
        # Ушедший клиент docker exec изнутри контейнера не виден: реле
        # оставалось работать и подтверждать путь keepalive, сессия висела
        # подключённой, а проверка пути отвечала silent до ручного
        # завершения процесса. Поэтому про уход сообщает хост ловушкой, а
        # освобождается ровно реле этого входа — по токену.
        sample=$(LC_ALL=C od -An -vtx1 -N16 /dev/urandom)
        token=${sample//[^0-9a-f]/}
        test ${#token} -eq 32 || fail 'Не удалось получить токен входа в сессию.'
        trap "compose exec -T vm python3 /opt/agent-docker/session.py --release '' $token || true
            reset_terminal" HUP TERM EXIT
        compose exec -e AGENT_DOCKER_SESSION_TIMEOUT="${SESSION_TIMEOUT:-5}" \
            -e AGENT_DOCKER_CONSOLE_MOUSE="${MOUSE:-app}" \
            -e AGENT_DOCKER_SESSION_ID="${SESSION_ID:-}" \
            -e AGENT_DOCKER_SESSION_TITLE="${SESSION_TITLE:-}" \
            -e AGENT_DOCKER_SESSION_TOKEN="$token" vm \
            python3 /opt/agent-docker/session.py "${direct[@]}"
        ;;
    vm-shell-check)
        configured
        # Читающая диагностика serial-оболочки: ждёт ли она ввод или в ней
        # работает приложение. Ни блокировки, ни сокета консоли, ни tty этот
        # режим не касается, поэтому его можно спрашивать при живом агенте.
        vm_running || fail "$VM_NAME остановлена: её оболочку диагностировать нечем."
        compose exec -T vm python3 /opt/agent-docker/console.py --shell '' ''
        ;;
    vm-session-claude)
        configured
        # Новая управляемая сессия рядом с уже работающими. Гостя здесь не
        # поднимаем и нового гостя не ждём: просили сессию рядом с живой, а у
        # остановленной ВМ живых сессий нет — для неё остаётся обычная цель
        # claude. Прежние сессии цель не трогает: tmux создаёт ещё одну на том
        # же общем сокете.
        vm_running || fail "$VM_NAME остановлена: запустите её или откройте агента целью claude."
        if test -z "${RESUME:-}"; then
            # Имя уникально и берётся без конвейера: tr -dc ... | head -c под
            # set -euo pipefail обрывается SIGPIPE и заканчивает цель.
            sample=$(LC_ALL=C od -An -vtx1 -N8 /dev/urandom)
            suffix=${sample//[^0-9a-f]/}
            test ${#suffix} -eq 16 || fail 'Не удалось получить имя новой сессии.'
            RESUME="claude-$suffix"
        fi
        printf 'Новая сессия: %s\n' "$RESUME"
        open_console "$target"
        ;;
    vm-console|claude|claude-auth|claude-logout)
        configured
        start_guest
        wait_ready
        rm -f -- "$VM_STATE/removed"
        open_console "$target"
        ;;
    *) fail 'Неизвестная цель Make.' ;;
esac
