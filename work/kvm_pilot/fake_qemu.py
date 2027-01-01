"""Только подставной получатель argv. Образ и программа QEMU никогда не исполняются."""

import ctypes
import os
import resource
import signal
import socket
import stat
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from pilot_machine import DISK, IMAGE, MOCK_ROM, READ_SEALS, SIZE_SEALS, check_medium, command
from pilot_spec import canonical, require, sha
from sealed_fixture import denied, seal


def descriptor_set():
    live = set()
    for name in os.listdir('/proc/self/fd'):
        try:
            os.fstat(int(name))
        except OSError:
            continue  # Дескриптор самого listdir уже закрыт.
        live.add(int(name))
    return live


def setup(args):
    require(sys.flags.isolated and sys.flags.no_site and sys.dont_write_bytecode
            and not set(os.environ) - {'LC_CTYPE'} and os.getcwd() == '/', 'bad_process')
    parent = os.getppid()
    libc = ctypes.CDLL(None)
    require(parent > 1 and libc.prctl(1, signal.SIGKILL, 0, 0, 0) == 0 and os.getppid() == parent,
            'lost_parent')
    resource.setrlimit(resource.RLIMIT_AS, (64 << 20, 64 << 20))
    values = [args[args.index('-bios') + 1]] + [args[i+1] for i, arg in enumerate(args) if arg == '-drive']
    rom, base, job = (int(item.rsplit('/', 1)[1]) for item in values)
    require(args == command(rom, base, job), 'wrong_command')
    require(descriptor_set() == {0, 1, 2, rom, base, job} and
            all(stat.S_ISFIFO(os.fstat(fd).st_mode) for fd in (0, 1)) and
            os.path.samefile('/proc/self/fd/2', '/dev/null'), 'unsafe_fds')
    check_medium(rom, MOCK_ROM, len(MOCK_ROM), READ_SEALS)
    image = os.pread(base, 513, 0)
    require(sha(image) == IMAGE, 'wrong_image')
    check_medium(base, image, 512, READ_SEALS)
    check_medium(job, bytes(512), DISK, SIZE_SEALS)
    return job, b'ARM1' + bytes.fromhex(sha(canonical(args)))


def main():
    job, ready = setup(sys.argv[1:])
    seal()
    denied(os.open, '/dev/null', os.O_RDONLY)
    for family in (socket.AF_UNIX, socket.AF_INET, socket.AF_INET6):
        denied(socket.socket, family, socket.SOCK_STREAM)
    # Фильтр уже загружен. Один байт от контроллера выпускает ровно одну проверку.
    if os.write(1, ready) != len(ready) or os.read(0, 2) != b'\x01':
        os._exit(70)
    sector = os.read(job, 512)
    checks = b'[[200,false],[400,false],[404,false],[429,true],[500,false],[503,true]]\n'
    if sector[:8] != b'A27IN01\n' or sector[40:] != (checks + b'{"retry":[429]}\n').ljust(472, b'\0'):
        os._exit(35)
    reply = b'A27OUT1\n' + sector[8:40] + checks + b'{"retry":[429,503]}\n'
    os._exit(33 if os.write(1, reply) == len(reply) else 70)


if __name__ == '__main__':
    try:
        main()
    except BaseException:
        os._exit(70)
