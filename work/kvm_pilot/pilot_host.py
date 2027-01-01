"""Локальная проверка кандидата. Не запускает QEMU, не открывает сокеты и не создаёт ВМ."""

from contextlib import ExitStack, contextmanager
import errno
import fcntl
import hashlib
import os
from pathlib import Path
import re
import stat
import time

from pilot_machine import IMAGE, LIMITS, MOCK_ROM, command, deliver, manifest, media
from pilot_spec import Denied, PROFILE, canonical, opened, plan, record, require, sha, small_file

POOL = Path('/var/lib/atrice-pilot')
BIN = Path('/usr/bin')
KVM = '/dev/kvm'
QEMU = 'qemu-system-x86_64'
GROUP = Path('/sys/fs/cgroup/atrice-pilot.slice')
MIB = 1024 * 1024
WINDOW = 1800
CHECKS = ('linux_x86_64', 'unprivileged_uid', 'management_isolation', 'kvm_device',
          'kvm_access', 'qemu_binary', 'cgroup_v2', 'available_memory')


def kernel(name):
    with opened(name) as fd:
        data = os.read(fd, 65537)
    require(0 < len(data) <= 65536, 'kernel_status')
    return data


def boot():
    value = kernel('/proc/sys/kernel/random/boot_id')
    require(re.fullmatch(rb'[0-9a-f]{8}(-[0-9a-f]{4}){3}-[0-9a-f]{12}\n', value), 'boot_identity')
    return sha(value)


def kvm_device(info):
    return stat.S_ISCHR(info.st_mode) and info.st_rdev == os.makedev(10, 232)


def unprivileged():
    ids = os.getresuid() + os.getresgid()
    if 0 in ids or 0 in os.getgroups() or len(set(ids[:3])) != 1 or len(set(ids[3:])) != 1:
        return False
    status = kernel('/proc/self/status')
    return all(re.search(rb'^' + tag + rb':\s+0+$', status, re.M) is not None
               for tag in (b'CapInh', b'CapPrm', b'CapEff', b'CapAmb'))


def management_closed():
    for name in ('/.dockerenv', '/run/.containerenv', '/run/docker.sock', '/run/podman/podman.sock'):
        try:
            os.lstat(name)
        except FileNotFoundError:
            continue
        if not name.endswith('.sock') or os.access(name, os.W_OK):
            return False
    return True


def memory():
    match = re.search(rb'^MemAvailable:\s+([0-9]+) kB$', kernel('/proc/meminfo'), re.M)
    return bool(match and int(match[1]) >= 2 * PROFILE['memory_mib'] * 1024)


def inventory():
    probes = {
        'linux_x86_64': lambda: os.uname().sysname == 'Linux' and os.uname().machine == 'x86_64',
        'unprivileged_uid': unprivileged,
        'management_isolation': management_closed,
        'kvm_device': lambda: kvm_device(os.lstat(KVM)),
        'kvm_access': lambda: os.access(KVM, os.R_OK | os.W_OK, follow_symlinks=False),
        'qemu_binary': lambda: stat.S_ISREG((BIN / QEMU).lstat().st_mode) and os.access(BIN / QEMU, os.X_OK),
        'cgroup_v2': lambda: {b'cpu', b'memory', b'pids'} <= set(kernel('/sys/fs/cgroup/cgroup.controllers').split()),
        'available_memory': memory,
    }
    results = {}
    for name, check in probes.items():
        try:
            results[name] = check()
        except (Denied, OSError, ValueError, NotImplementedError):
            results[name] = False
    return results


def trusted(info):
    require(info.st_uid == 0 and not info.st_mode & 0o022, 'unsafe_owner')


@contextmanager
def system_directory(path):
    # Фиксированные абсолютные пути. Проверяем в том числе родителей без перехода по ссылкам.
    require(path.is_absolute() and '..' not in path.parts, 'unsafe_owner')
    with ExitStack() as stack:
        fd = None
        for part in path.parts:
            fd = stack.enter_context(opened(part, parent=fd, directory=True))
            trusted(os.fstat(fd))
        yield fd


def check_permit(grant, now):
    expected = dict(version='atrice.pilot.preflight/2', uid=os.getuid(), gid=os.getgid(),
                    boot_sha256=boot(), plan_sha256=plan()['plan_sha256'], image_sha256=IMAGE,
                    loader_sha256=manifest()['loader_sha256'])
    require(grant.keys() == expected.keys() | {'not_before', 'expires_at', 'nonce',
                                              'bios_sha256', 'qemu_sha256'}, 'permit_scope')
    require(canonical({k: grant[k] for k in expected}) == canonical(expected), 'permit_scope')
    require(grant['bios_sha256'] != sha(MOCK_ROM), 'mock_firmware')
    for name, length in (('nonce', 32), ('bios_sha256', 64), ('qemu_sha256', 64)):
        value = grant[name]
        require(isinstance(value, str) and len(value) == length and re.fullmatch('[0-9a-f]+', value),
                'permit_scope')
    start, end = grant['not_before'], grant['expires_at']
    require(type(start) is int and type(end) is int and 0 < start <= now < end
            and end - start <= WINDOW and now + PROFILE['wall_s'] + PROFILE['stop_grace_s'] < end,
            'permit_expired')


def owner_file(fd, mode):
    info = os.fstat(fd)
    trusted(info)
    require(info.st_gid == os.getgid() and stat.S_IMODE(info.st_mode) == mode, 'permit_permissions')


def check_executable(fd):
    # Только x86-64 ELF, без интерпретации скриптов и дополнительных файловых capabilities.
    header = os.pread(fd, 64, 0)
    require(len(header) == 64 and header[:7] == b'\x7fELF\x02\x01\x01'
            and header[16:18] in (b'\x02\x00', b'\x03\x00') and header[18:20] == b'\x3e\x00',
            'invalid_vmm')
    try:
        os.getxattr(fd, 'security.capability')
    except OSError as exc:
        require(exc.errno == errno.ENODATA, 'unknown_capabilities')
    else:
        raise Denied('privileged_vmm')


def check_asset(parent, filename, expected, image=False):
    with opened(filename, parent=parent) as fd:
        before = os.fstat(fd)
        trusted(before)
        require(stat.S_ISREG(before.st_mode) and before.st_nlink == 1
                and 0 < before.st_size <= (1 if image else 128) * MIB, 'invalid_asset')
        if image:
            owner_file(fd, 0o440)
            if filename == 'base.raw':
                require(before.st_size == 512 and expected == IMAGE, 'invalid_asset')
            else:
                require(filename == 'bios.bin' and before.st_size % 65536 == 0, 'invalid_asset')
        else:
            require(not before.st_mode & (stat.S_ISUID | stat.S_ISGID)
                    and os.access(filename, os.X_OK, dir_fd=parent, follow_symlinks=False), 'invalid_asset')
            check_executable(fd)
        digest = hashlib.sha256()
        left = before.st_size
        data = bytearray()
        while left:
            part = os.read(fd, min(MIB, left))
            require(part, 'invalid_asset')
            digest.update(part)
            if image:
                data.extend(part)
            left -= len(part)
        after = os.fstat(fd)
        require(not os.read(fd, 1) and before.st_ctime_ns == after.st_ctime_ns and
                digest.hexdigest() == expected, 'asset_changed')
        return bytes(data)


def scratch(pool):
    with opened('scratch', parent=pool, directory=True) as fd:
        meta = os.fstat(fd)
        require(meta.st_uid == os.getuid() and meta.st_gid == os.getgid()
                and stat.S_IMODE(meta.st_mode) == 0o700, 'unsafe_scratch')
        with os.scandir(fd) as entries:
            require(next(entries, None) is None, 'scratch_occupied')
        fs = os.fstatvfs(fd)
        require(not fs.f_flag & os.ST_RDONLY and
                fs.f_bavail * fs.f_frsize >= 2 * PROFILE['scratch_mib'] * MIB, 'scratch_capacity')
        return [meta.st_dev, meta.st_ino]


def authority(pool):
    with opened('permit.json', parent=pool) as fd:
        owner_file(fd, 0o640)
        grant = record(small_file(fd, 2048, 'invalid_permit'))
        check_permit(grant, int(time.time()))
        return grant


def check_api():
    # Только KVM_GET_API_VERSION после проверки допуска. KVM_CREATE_VM отсутствует.
    fd = os.open(KVM, os.O_RDWR | os.O_CLOEXEC | os.O_NOFOLLOW | os.O_NONBLOCK)
    try:
        require(kvm_device(os.fstat(fd)) and fcntl.ioctl(fd, 0xAE00, 0) == 12, 'kvm_api')
    finally:
        os.close(fd)


def empty_group():
    """Только чтение. Эти значения не доказывают членство будущего процесса."""
    with system_directory(GROUP) as group:
        def read(name):
            with opened(name, parent=group) as fd:
                trusted(os.fstat(fd))
                require(not os.access(name, os.W_OK, dir_fd=group), 'manager_access')
                data = os.read(fd, 4097)
                require(len(data) <= 4096 and not os.read(fd, 1), 'cgroup_unavailable')
                return data.decode('ascii').strip()

        require(read('cgroup.type') == 'domain' and not read('cgroup.procs')
                and 'populated 0' in read('cgroup.events').splitlines()
                and read('cgroup.freeze') == '0', 'cgroup_busy')
        require(all(read(k) == v for k, v in LIMITS.items()), 'cgroup_limits')
        stop = os.stat('cgroup.kill', dir_fd=group, follow_symlinks=False)
        trusted(stop)
        require(stat.S_ISREG(stop.st_mode) and not os.access('cgroup.kill', os.W_OK, dir_fd=group),
                'manager_access')
        with os.scandir(group) as children:
            require(not any(e.is_dir(follow_symlinks=False) for e in children), 'cgroup_busy')
        return os.fstat(group).st_ino


def inspect(*, loader=False):
    facts = inventory()
    reasons = [key for key in CHECKS if facts.get(key) is not True]
    try:
        with system_directory(POOL) as pool:
            permit = authority(pool)
            if reasons:
                return reasons, None
            workspace = scratch(pool)
            with system_directory(BIN) as binaries:
                check_asset(binaries, QEMU, permit['qemu_sha256'])
            image = check_asset(pool, 'base.raw', permit['image_sha256'], image=True)
            firmware = check_asset(pool, 'bios.bin', permit['bios_sha256'], image=True)
            binding = sha(canonical([permit, workspace]))
            if loader:
                inode = empty_group()
                with media(firmware, image, bytes.fromhex(binding)) as fds:
                    command(*fds)  # Собрать и проверить носители, без запуска и без записи в cgroup.
                    deliver(fds, bytes.fromhex(binding))
                require(empty_group() == inode, 'host_changed')
            # За время чтения образа полномочия и каталог могли измениться.
            require(authority(pool) == permit and scratch(pool) == workspace, 'host_changed')
            check_api()
            return [], dict(binding=binding, loader_sha256=permit['loader_sha256'],
                            bios_sha256=permit['bios_sha256'], expires_at=permit['expires_at'],
                            image_sha256=permit['image_sha256'],
                            qemu_sha256=permit['qemu_sha256'])
    except FileNotFoundError:
        reasons.append('host_files_missing')
    except Denied as exc:
        reasons.append(str(exc))
    except (OSError, ValueError):
        reasons.append('host_unavailable')
    return reasons, None
