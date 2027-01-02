"""Локальный Gitleaks. Только проверенный двоичный файл, stdin и число находок."""

import ctypes
import errno
import hashlib
import os
import re
import resource
import shutil
import subprocess
import tempfile
import time
from pathlib import Path

VERSION = '8.30.1'
BINARY_SHA256 = '88f91962aa2f93ac6ab281d553b9e125f5197bbbce38f9f2437f7299c32e5509'
# Встроенные правила входят в хеш бинарника. Рабочий каталог и конфигурация
# принадлежат хосту. Файлы .gitleaks* из выдаваемого дерева сюда не попадают.
CONFIG = b'[extend]\nuseDefault = true\n'
TEMPLATE = b'{{len .}}'
BATCH = 4 * 1024 * 1024
SCAN_TIMEOUT = 30
TOTAL_TIMEOUT = 120


class Denied(Exception):
    """Только фиксированные коды. Не включать содержимое, имена и сообщения Git."""


def binary() -> bytes:
    name = shutil.which('gitleaks')
    if not name:
        raise Denied('scanner-missing')
    path = Path(name)
    if not path.is_file() or path.stat().st_size > 32 * 1024 * 1024:
        raise Denied('scanner-binary')
    data = path.read_bytes()
    if hashlib.sha256(data).hexdigest() != BINARY_SHA256:
        raise Denied('scanner-digest')
    return data


def offline() -> None:
    """Linux, libseccomp2. Отключаем сеть до exec, включая проверку версии."""
    resource.setrlimit(resource.RLIMIT_CORE, (0, 0))
    # Встроенный RE2/Wasm резервирует 4 ГиБ виртуальных адресов до
    # разбора аргументов. Лимит данных и ограничения хоста не повышаем.
    for kind, bound in ((resource.RLIMIT_AS, 6 * 1024 ** 3), (resource.RLIMIT_DATA, 1024 ** 3)):
        maximum = resource.getrlimit(kind)[1]
        limit = bound if maximum == resource.RLIM_INFINITY else min(bound, maximum)
        resource.setrlimit(kind, (limit, limit))
    lib = ctypes.CDLL('libseccomp.so.2')
    lib.seccomp_init.argtypes = [ctypes.c_uint32]
    lib.seccomp_init.restype = ctypes.c_void_p
    lib.seccomp_rule_add.argtypes = [ctypes.c_void_p, ctypes.c_uint32, ctypes.c_int, ctypes.c_uint]
    lib.seccomp_load.argtypes = [ctypes.c_void_p]
    lib.seccomp_release.argtypes = [ctypes.c_void_p]
    ctx = lib.seccomp_init(0x7fff0000)  # SCMP_ACT_ALLOW
    if not ctx:
        raise OSError
    try:
        # Никаких унаследованных сокетов. Запрещены также новые сокеты
        # через io_uring и соединения через локальные прокси.
        for name in (b'socket', b'socketpair', b'connect', b'io_uring_setup'):
            number = lib.seccomp_syscall_resolve_name(name)
            if number < 0 or lib.seccomp_rule_add(ctx, 0x00050000 | errno.EPERM, number, 0):
                raise OSError
        if lib.seccomp_load(ctx):
            raise OSError
    finally:
        lib.seccomp_release(ctx)


class Gitleaks:
    """Проверяет только байты проекции. Вызывается из отдельного однопоточного процесса."""

    def __init__(self) -> None:
        self.deadline = time.monotonic() + TOTAL_TIMEOUT
        self.pending = bytearray()
        self.scanned = 0

    def __enter__(self) -> 'Gitleaks':
        # Не наследуем TMPDIR из проекта или git-hook. Каталог 0700,
        # отдельный от репозитория и от каталога данных зеркала.
        self.tmp = tempfile.TemporaryDirectory(prefix='atrice-scan-', dir='/tmp')
        try:
            self.folder = Path(self.tmp.name).resolve()
            self.executable = self.folder / 'gitleaks'
            # Проверка и запуск одних и тех же байтов, даже если изменился PATH.
            self.executable.write_bytes(binary())
            self.executable.chmod(0o500)
            (self.folder / 'rules.toml').write_bytes(CONFIG)
            (self.folder / 'count.tmpl').write_bytes(TEMPLATE)
            result = self.run(['version'], b'')
            if result.returncode or result.stderr or result.stdout.strip() != VERSION.encode():
                raise Denied('scanner-version')
        except BaseException:
            self.tmp.cleanup()
            raise
        return self

    def __exit__(self, kind: object, *_: object) -> None:
        try:
            if kind is None:
                self.flush()
        finally:
            self.tmp.cleanup()

    def run(self, args: list[str], data: bytes) -> subprocess.CompletedProcess[bytes]:
        remaining = self.deadline - time.monotonic()
        if remaining <= 0:
            raise Denied('scanner-timeout')
        try:
            return subprocess.run(
                [str(self.executable), *args], input=data, capture_output=True, cwd=self.folder,
                timeout=min(remaining, SCAN_TIMEOUT), preexec_fn=offline, close_fds=True,
                env={'HOME': str(self.folder), 'TMPDIR': str(self.folder), 'LC_ALL': 'C', 'GOMAXPROCS': '2'})
        except subprocess.TimeoutExpired:
            raise Denied('scanner-timeout') from None
        except (OSError, subprocess.SubprocessError):
            raise Denied('scanner-error') from None

    def add(self, data: bytes) -> None:
        if len(self.pending) + len(data) > BATCH:
            self.flush()
        # Не используем имена файлов, ignore или diff. Отдельные записи
        # разграничены пустыми строками. Одну запись не режем между запусками.
        self.pending.extend(b'\n\n')
        self.pending.extend(data)

    def flush(self) -> None:
        if not self.pending:
            return
        data = bytes(self.pending) + b'\n'
        self.pending.clear()
        result = self.run([
            'stdin', '--config=rules.toml', '--ignore-gitleaks-allow', '--gitleaks-ignore-path=.',
            '--redact=100', '--no-banner', '--no-color', '--log-level=info', '--exit-code=23',
            '--report-format=template', '--report-template=count.tmpl', '--report-path=-',
        ], data)
        if result.returncode == 23:
            raise Denied('gitleaks')
        # В этой версии счётчик отражает байты фрагментов до декодирования.
        # Пустой/неполный ответ, пропуск файла и любая диагностика закрывают выдачу.
        counts = re.findall(rb' INF scanned ~(\d+) bytes ', result.stderr)
        if (result.returncode or result.stdout.strip() != b'0' or counts != [str(len(data)).encode()]
                or b' INF no leaks found' not in result.stderr or len(result.stderr.splitlines()) != 2):
            raise Denied('scanner-error')
        self.scanned += len(data)
