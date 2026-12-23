#!/bin/bash
# Вызывается из manage.sh. Образ диска и содержимое архива обрабатываются без сети.
archive_key() {
    set +x
    local repeat
    if [[ -n ${ARCHIVE_KEY_FD:-} ]]; then
        [[ $ARCHIVE_KEY_FD =~ ^[3-8]$ ]] || fail 'Нужен дескриптор ключа от 3 до 8.'
        IFS= read -r archive_password <&"$ARCHIVE_KEY_FD"
        exec {ARCHIVE_KEY_FD}<&-
    else
        IFS= read -rs -p 'Пароль архива: ' archive_password </dev/tty
        printf '\n' >&2
        if [[ $target == vm-export ]]; then
            IFS= read -rs -p 'Повторите пароль: ' repeat </dev/tty
            printf '\n' >&2
            [[ $repeat == "$archive_password" ]] || fail 'Пароли не совпадают.'
        fi
    fi
    [[ -n $archive_password ]] || fail 'Пароль архива обязателен.'
}

archive_gpg() {
    gpg --no-options --homedir "$scratch/gpg" --batch --no-symkey-cache --pinentry-mode loopback \
        --passphrase-fd 3 --output - "$@" 3<<<"$archive_password"
}

export_guest() {
    configured
    [[ ! -e $ARCHIVE && ! -L $ARCHIVE ]] || fail 'Файл архива уже существует.'
    exec 9>"$VM_STATE/services.lock"
    flock -n 9 || fail "Идёт обслуживание $VM_NAME."
    local running volumes guest base field
    running=$(compose ps -q vm) || fail 'Не удалось проверить состояние ВМ.'
    [[ -z $running ]] || fail "Сначала штатно остановите $VM_NAME. Остановка завершит процессы tmux."
    volumes=$(service_volumes) || fail 'Не удалось определить тома ВМ.'
    read -r guest base <<< "$volumes"
    docker volume inspect "$guest" "$base" >/dev/null
    running=$(docker ps -q --filter "volume=$guest") || fail 'Не удалось проверить занятость тома.'
    [[ -z $running ]] || fail 'Том используется другим контейнером.'
    archive_key
    mkdir -m 755 "$scratch/meta"
    for field in resources allowed-domains alias session-names.json; do
        if [[ -e $VM_STATE/$field ]]; then
            [[ -f $VM_STATE/$field && ! -L $VM_STATE/$field ]] || fail 'Неверный тип файла настроек.'
            cp -- "$VM_STATE/$field" "$scratch/meta/$field"
        else
            : >"$scratch/meta/$field"
        fi
        chmod 644 "$scratch/meta/$field"
    done
    printf 'atrice-kvm-1\n' >"$scratch/meta/format"
    chmod 644 "$scratch/meta/format"
    draft=$(mktemp -- "$ARCHIVE.XXXXXXXX")
    docker run "${isolated[@]}" --mount "type=volume,src=$guest,dst=/guest,readonly" \
        --mount "type=volume,src=$base,dst=/images,readonly" \
        --mount "type=bind,src=$scratch/meta,dst=/meta,readonly" "$image" bash -ec '
        cd /tmp
        boot=/images
        if test -f /guest/portable-id; then boot=/guest; fi
        for file in /guest/profile.json /guest/disk.qcow2 "$boot/vmlinuz" "$boot/initrd.img"; do
            test -s "$file" && test -f "$file" && test ! -L "$file" || exit 1
        done
        qemu-img convert -c -f qcow2 -O qcow2 /guest/disk.qcow2 disk.qcow2
        tar -cf - -C /meta format resources allowed-domains alias session-names.json \
            -C /guest profile.json -C "$boot" vmlinuz initrd.img -C /tmp disk.qcow2
    ' | archive_gpg --symmetric --cipher-algo AES256 --compress-algo none >"$draft"
    ln -T -- "$draft" "$ARCHIVE"
    printf 'Архив %s записан. В нём есть история и учётные данные гостя.\n' "$VM_NAME"
}

restore_disk() {
    docker run -i "${isolated[@]}" --mount "type=volume,src=$guest,dst=/guest" "$image" bash -ec '
        cd /guest
        set -- format resources allowed-domains alias session-names.json profile.json vmlinuz initrd.img disk.qcow2
        tar --no-same-owner --no-same-permissions --ignore-zeros --no-recursion -xf - -- "$@"
        for file; do
            test -f "$file" && test ! -L "$file" && test "$(stat -c %h "$file")" = 1 || exit 1
        done
        test "$(cat format)" = atrice-kvm-1
        test -s vmlinuz && test -s initrd.img || exit 1
        for file in resources allowed-domains alias session-names.json profile.json; do
            test "$(stat -c %s "$file")" -le 4194304
        done
        read -r cpu ram disk rest <resources
        [[ "$cpu $ram $disk" =~ ^[1-9][0-9]{0,5}\ [1-9][0-9]{0,5}\ [1-9][0-9]{0,5}$ && -z $rest ]]
        id=$(node -p "require(\"./profile.json\").vm_id")
        [[ $id =~ ^vm-[0-9]{2,3}$ ]]
        python3 /opt/agent-docker/vm-profile.py profile.json "$id" "$cpu" "$ram" "$disk" --retain-existing-identity --seed virtio >/dev/null
        qemu-img info -f qcow2 --output=json disk.qcow2 >info
        node -e "const i=JSON.parse(require(\"fs\").readFileSync(\"info\")); if (i[\"backing-filename\"] || i[\"format-specific\"].data[\"data-file\"] || i[\"virtual-size\"]!==Number(process.argv[1])*2**30)process.exit(1)" "$disk"
        qemu-img check -q -f qcow2 disk.qcow2
        printf "%s\n" "$id" >portable-id
        chmod 600 disk.qcow2 profile.json
        tar -cf - resources alias session-names.json allowed-domains
        rm -- format resources alias session-names.json allowed-domains info
    '
}

import_guest() {
    [[ -f $ARCHIVE && ! -L $ARCHIVE ]] || fail 'Укажите обычный файл архива.'
    local destination=$VM_STATE
    [[ ! -e $destination && ! -L $destination ]] || fail "Идентификатор $VM_NAME занят. Выберите свободный."
    new_state=$(mktemp -d "$state_root/.import.XXXXXXXX")
    VM_STATE=$new_state
    exec 9>"$VM_STATE/services.lock"
    flock -n 9
    local volumes existing base guest
    unset VCPU RAM_MB DISK_GB
    load_config
    volumes=$(service_volumes) || fail 'Не удалось определить тома ВМ.'
    read -r guest base <<< "$volumes"
    existing=$(docker volume ls -q) || fail 'Не удалось проверить тома Docker.'
    if grep -Fxq -- "$guest" <<<"$existing"; then fail 'Том уже существует. Перезапись запрещена.'; fi
    archive_key
    configure_proxy
    build_image
    prepare_base
    local owner
    owner=$(cat /proc/sys/kernel/random/uuid)
    docker volume create --label "atrice.import=$owner" --label "com.docker.compose.project=$project_prefix-$VM_NAME" \
        --label com.docker.compose.volume=guest "$guest" >/dev/null
    [[ $(docker volume inspect --format '{{index .Labels "atrice.import"}}' "$guest") == "$owner" ]] ||
        fail 'Том уже занят.'
    new_volume=$guest
    mkdir "$scratch/config"
    archive_gpg --decrypt <"$ARCHIVE" | restore_disk |
        tar --no-same-owner --no-same-permissions -C "$scratch/config" -xf - resources alias session-names.json allowed-domains
    (VM_STATE="$scratch/config"; load_config)
    chmod 644 "$scratch/config/allowed-domains"
    mv "$scratch/config/"{allowed-domains,alias,session-names.json,resources} "$VM_STATE/"
    mv -Tn -- "$new_state" "$destination"
    [[ ! -d $new_state ]] || fail 'Идентификатор уже занят.'
    new_volume= new_state=
    printf '%s импортирована и выключена. Запустите её через /settings. Настройки Git-шлюза задаются на хосте.\n' "$VM_NAME"
}

portable_vm() (
    [[ -n ${VM:-} && ${ARCHIVE:-} == /* ]] || fail 'Укажите VM и абсолютный путь ARCHIVE.'
    command -v gpg >/dev/null || fail 'Для защиты архива установите GnuPG.'
    local scratch draft= new_state= new_volume= archive_password=
    local -a isolated=(--rm --log-driver none --pull never --network none --cap-drop ALL --security-opt no-new-privileges)
    scratch=$(mktemp -d)
    trap 'if [[ -n $draft ]]; then rm -f -- "$draft"; fi
          if [[ -n $new_volume ]]; then docker volume rm "$new_volume" >/dev/null || printf "Проверьте том %s\\n" "$new_volume" >&2; fi
          if [[ -n $new_state ]]; then rm -rf -- "$new_state"; fi
          rm -rf -- "$scratch"' EXIT
    mkdir -m 700 "$scratch/gpg"
    if [[ $target == vm-export ]]; then export_guest; else import_guest; fi
)
