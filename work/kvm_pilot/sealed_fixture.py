"""Фиксированная репетиция в отдельном процессе Linux. Нет интерпретатора заданий."""

import ctypes
import errno
import fcntl
import os
import resource
import socket
import stat
import sys


def seal():
    """После загрузки фильтра доступны только чтение и запись открытых файлов и выход."""
    lib = ctypes.CDLL('libseccomp.so.2')
    u32, ptr, num = ctypes.c_uint32, ctypes.c_void_p, ctypes.c_int
    lib.seccomp_init.argtypes = [u32]
    lib.seccomp_init.restype = ptr
    lib.seccomp_syscall_resolve_name.argtypes = [ctypes.c_char_p]
    lib.seccomp_rule_add.argtypes = [ptr, u32, num, ctypes.c_uint]
    lib.seccomp_load.argtypes = [ptr]
    # SCMP_ACT_ERRNO(EPERM) по умолчанию. libseccomp включает no_new_privs.
    ctx = lib.seccomp_init(0x00050000 | errno.EPERM)
    if not ctx:
        os._exit(70)
    for name in (b'read', b'write', b'exit', b'exit_group', b'rt_sigreturn'):
        syscall = lib.seccomp_syscall_resolve_name(name)
        if syscall < 0 or lib.seccomp_rule_add(ctx, 0x7fff0000, syscall, 0):
            os._exit(70)
    for kind, limit in ((resource.RLIMIT_CORE, 0), (resource.RLIMIT_FSIZE, 256),
                        (resource.RLIMIT_CPU, 2), (resource.RLIMIT_NOFILE, 3)):
        resource.setrlimit(kind, (limit, limit))
    if lib.seccomp_load(ctx):
        os._exit(70)


def denied(operation, *args):
    try:
        operation(*args)
    except OSError as exc:
        if exc.errno == errno.EPERM:
            return
    os._exit(71)


def main():
    if len(sys.argv) != 1 or not sys.flags.isolated or not sys.flags.no_site:
        os._exit(70)
    for fd, mode in ((0, os.O_RDONLY), (1, os.O_WRONLY)):
        meta = os.fstat(fd)
        if (not stat.S_ISREG(meta.st_mode) or meta.st_nlink != 1 or meta.st_uid != os.geteuid()
                or fcntl.fcntl(fd, fcntl.F_GETFL) & os.O_ACCMODE != mode):
            os._exit(70)
    seal()
    # Временные маркеры без данных. Не обращаемся к сети или живым секретам.
    for name in ('../neighbor', '../key-marker', '../history', 'checks.json'):
        denied(os.open, name, os.O_RDONLY)
    for family in (socket.AF_INET, socket.AF_INET6, socket.AF_UNIX):
        denied(socket.socket, family, socket.SOCK_STREAM)
    if os.read(0, 257) != b'{"retry":[429]}\n':
        os._exit(72)
    proposed = b'{"retry":[429,503]}\n'
    os._exit(0 if os.write(1, proposed) == len(proposed) else 72)


if __name__ == '__main__':
    try:
        main()
    except BaseException:
        os._exit(70)
