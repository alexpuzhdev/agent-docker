#!/bin/bash
# Обслуживание диска в отдельной ВМ без сети и без монтирования на хосте.
set -euo pipefail
image=$1 guest=$2 base=$3
docker volume inspect "$guest" "$base" >/dev/null
# В контейнер передаётся только набор установщика, без каталога состояния.
tar -cf - v2/{install-sessions-guest.sh,session-responder.py,sessions-responder.py,task-hook.py,task-settings.json} \
    v2/{guest-workspace.py,prepare-guest.sh} \
    v2/atrice-{session,sessions,tmux-server}.service v2/atrice-{control,session}.rules \
    v2/atrice-{sessions,tasks}.tmpfiles.conf v2/atrice-tmux-profile.sh |
docker run --rm -i --pull never --network none --cap-drop ALL --security-opt no-new-privileges \
    --device /dev/kvm --mount "type=volume,source=$guest,target=/guest" \
    --mount "type=volume,source=$base,target=/images,readonly" "$image" bash -ec '
set -o pipefail
cd /tmp
cat >payload.tar
test -f /guest/disk.qcow2 && test ! -L /guest/disk.qcow2 || exit 1
# Отдельный диск для сценария PID 1. Корень служебной ВМ одноразовый.
cat >boot << "BOOT"
export PATH=/usr/sbin:/usr/bin:/sbin:/bin
set -eu
trap "sync; echo o >/proc/sysrq-trigger" EXIT
mount -t tmpfs tmpfs /run
cd /run
tar -xf /dev/vdd
mkdir target
mount -t ext4 -o nodev,nosuid,noexec /dev/vdb1 target
bash v2/install-sessions-guest.sh --install --root /run/target --with-tasks --with-workspace
bash v2/install-sessions-guest.sh --check --root /run/target --with-tasks --with-workspace
umount target
echo ATRICE_SERVICES_CHECKED
exit 0
BOOT
truncate -s %512 boot
snapshot=atrice-services-$(date -u +%Y%m%dT%H%M%SZ)
qemu-img snapshot -c "$snapshot" /guest/disk.qcow2
echo "Снимок перед обновлением $snapshot"
timeout 120 qemu-system-x86_64 -accel kvm -cpu host,-vmx,-svm -m 768 -nodefaults -no-reboot \
    -sandbox on,obsolete=deny,elevateprivileges=deny,spawn=deny,resourcecontrol=deny \
    -display none -monitor none -serial stdio -nic none \
    -kernel /images/vmlinuz -initrd /images/initrd.img \
    -append "root=/dev/vda1 ro console=ttyS0 quiet panic=1 init=/bin/bash -- /dev/vdc" \
    -drive file=/images/base.qcow2,if=virtio,format=qcow2,snapshot=on \
    -drive file=/guest/disk.qcow2,if=virtio,format=qcow2 \
    -drive file=boot,if=virtio,format=raw,readonly=on \
    -drive file=payload.tar,if=virtio,format=raw,readonly=on </dev/null | tee result
grep -qx "ATRICE_SERVICES_CHECKED[[:space:]]*" result || exit 1
echo "Службы обновлены и проверены. ВМ осталась выключенной."
'
