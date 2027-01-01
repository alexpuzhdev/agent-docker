"""Профиль A27 и одноразовые носители. Здесь нет вызова гипервизора."""

from contextlib import ExitStack, contextmanager
import fcntl
import os
import stat

from pilot_spec import HERE, PROFILE, canonical, opened, original, plan, require, sha, small_file, verify

IMAGE = 'f68d8ce5f5c9431ec958e9da98d36053ce48e5e66dd583fb743be3a0eb4c04bd'
DISK = PROFILE['scratch_mib'] << 20
MOCK_ROM = b'A27 fake firmware - no boot'.ljust(65536, b'\0')
EXIT_OK = 33
LIMITS = {'cpu.max': '100000 100000', 'memory.max': '805306368',
          'memory.swap.max': '0', 'pids.max': '32'}
# Фиксированная спецификация предполагаемого execve. Единственные подстановки —
# три уже открытых дескриптора процесса. Ни пути оператора, ни данные задания сюда не попадают.
ARGV = (
    '/usr/bin/qemu-system-x86_64', '-no-user-config', '-nodefaults', '-no-reboot',
    '-machine', 'pc-i440fx-8.2,accel=kvm,dump-guest-core=off,mem-merge=off',
    '-cpu', 'host,-vmx,-svm', '-smp', '1', '-m', '512M',
    '-sandbox', 'on,obsolete=deny,elevateprivileges=deny,spawn=deny,resourcecontrol=deny',
    '-display', 'none', '-monitor', 'none', '-serial', 'none', '-parallel', 'none', '-nic', 'none',
    '-bios', '/proc/self/fd/{rom}', '-boot', 'strict=on,menu=off',
    '-drive', 'if=none,id=base,format=raw,readonly=on,file=/proc/self/fd/{base}',
    '-device', 'virtio-blk-pci,drive=base,bootindex=1,romfile=',
    '-drive', 'if=none,id=job,format=raw,readonly=off,file=/proc/self/fd/{job}',
    '-device', 'virtio-blk-pci,drive=job,bootindex=2,romfile=',
    '-chardev', 'stdio,id=result,signal=off,mux=off',
    '-device', 'isa-debugcon,iobase=0xe9,chardev=result',
    '-device', 'isa-debug-exit,iobase=0xf4,iosize=0x04',
)
SOURCES = ('__main__.py', 'boot.s', 'pilot_spec.py', 'pilot_host.py', 'pilot_review.py', 'pilot_lab.py',
           'pilot_machine.py', 'pilot_loader.py', 'pilot_bridge.py', 'fake_qemu.py', 'sealed_fixture.py')
# Linux x86-64 UAPI, linux/fcntl.h и linux/memfd.h. В некоторых сборках
# CPython 3.12 эти константы не экспортируются. Отказ ядра не обходится.
ADD_SEALS, GET_SEALS = 1033, 1034
MFD_NOEXEC_SEAL, SEAL_EXEC = 0x08, 0x20
SIZE_SEALS = SEAL_EXEC | 0x04 | 0x02 | 0x01  # GROW, SHRINK, SEAL
READ_SEALS = SIZE_SEALS | 0x08  # WRITE


def manifest():
    hashes = {}
    for name in SOURCES:
        with opened(HERE / name) as fd:
            hashes[name] = sha(small_file(fd, 65536, 'invalid_loader'))
    recipe = dict(version='atrice.pilot.loader/1', plan_sha256=plan()['plan_sha256'],
                  revision=sha(canonical(hashes)), image_sha256=IMAGE, image_bytes=512,
                  argv=ARGV, cgroup=LIMITS, launch=False, protocol='A27IN01/A27OUT1')
    return dict(recipe=recipe, loader_sha256=sha(canonical(recipe)))


def command(rom, base, job):
    fds = (rom, base, job)
    require(all(type(n) is int and 3 <= n < 2**31 for n in fds) and len(set(fds)) == 3, 'invalid_fds')
    return [arg.format(rom=rom, base=base, job=job) for arg in ARGV]


def request(binding):
    source = original()
    require(type(binding) is bytes and len(binding) == 32, 'invalid_binding')
    return (b'A27IN01\n' + binding + source['checks.json'] + source['retry.json']).ljust(512, b'\0')


def response(binding, frame):
    """Ни статуса, ни отчёта гостя не принимаем. Вычисляем их из всех байтов ответа."""
    require(len(binding) == 32 and frame[:40] == b'A27OUT1\n' + binding, 'wrong_delivery')
    boundary = 40 + len(original()['checks.json'])
    return verify({'checks.json': frame[40:boundary], 'retry.json': frame[boundary:]})


@contextmanager
def medium(name, data, capacity, seals):
    require(os.uname().sysname == 'Linux' and os.uname().machine == 'x86_64', 'wrong_platform')
    fd = os.memfd_create(name, os.MFD_ALLOW_SEALING | os.MFD_CLOEXEC | MFD_NOEXEC_SEAL)
    try:
        require(fd >= 3 and 0 < len(data) <= capacity, 'invalid_medium')
        os.fchmod(fd, 0o400 if seals == READ_SEALS else 0o600)
        os.ftruncate(fd, capacity)
        require(os.pwrite(fd, data, 0) == len(data), 'short_write')
        require(fcntl.fcntl(fd, GET_SEALS) == SEAL_EXEC, 'missing_noexec')
        fcntl.fcntl(fd, ADD_SEALS, seals & ~SEAL_EXEC)
        yield fd
    finally:
        os.close(fd)


def check_medium(fd, data, capacity, seals):
    meta = os.fstat(fd)
    require(stat.S_ISREG(meta.st_mode) and meta.st_nlink == 0 and meta.st_size == capacity
            and not meta.st_mode & 0o111 and fcntl.fcntl(fd, GET_SEALS) == seals, 'unsafe_medium')
    require(os.pread(fd, len(data), 0) == data, 'medium_changed')
    # Вне сектора задания весь рабочий диск обязан остаться нулевым.
    for offset in range(len(data), capacity, 1024 * 1024):
        size = min(capacity - offset, 1024 * 1024)
        require(os.pread(fd, size, offset) == bytes(size), 'unexpected_disk_data')


@contextmanager
def media(rom, image, binding):
    require(len(image) == 512 and sha(image) == IMAGE, 'wrong_image')
    require(0 < len(rom) <= 1024 * 1024 and len(rom) % 65536 == 0, 'wrong_firmware')
    items = (('rom', rom, len(rom), READ_SEALS), ('base', image, 512, READ_SEALS),
             ('job', bytes(512), DISK, SIZE_SEALS))
    with ExitStack() as stack:
        fds = tuple(stack.enter_context(medium(*item)) for item in items)
        for fd, item in zip(fds, items):
            check_medium(fd, *item[1:])
        yield fds
        for fd, item in zip(fds[:2], items[:2]):
            check_medium(fd, *item[1:])
        check_medium(fds[2], request(binding), DISK, SIZE_SEALS)


def deliver(fds, binding):
    """Заполнить пустой диск только после повторной проверки права конкретной доставки."""
    fd = fds[2]
    require(os.pread(fd, 512, 0) == bytes(512), 'occupied_medium')
    require(os.pwrite(fd, request(binding), 0) == 512, 'short_write')
