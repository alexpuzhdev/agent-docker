import argparse
import json
import os
import re
import resource
import signal
import socketserver
import subprocess
import tempfile
import threading
import time
from functools import partial
from pathlib import Path
from typing import ClassVar


class PushRequest(socketserver.StreamRequestHandler):
    MAX_BYTES = 256 * 1024 * 1024
    ALIAS = re.compile(r'[a-z](?:[a-z0-9-]{0,30}[a-z0-9])?')

    def handle(self) -> None:
        try:
            self.wfile.write(self.publish())
        except (OSError, ValueError, KeyError, TypeError, subprocess.SubprocessError):
            try:
                self.wfile.write(b'failed\n')
            except OSError:
                return

    @staticmethod
    def limit_job(scanner: bool = False) -> None:
        # У штатного Gitleaks движок RE2/Wasm резервирует 4 ГиБ PROT_NONE.
        # Лимит данных остаётся жёстким. Только дочерний сканер поднимает
        # мягкий лимит адресов, для index-pack действует свой более низкий.
        gib = 1024 ** 3
        if scanner:
            maximum = resource.getrlimit(resource.RLIMIT_AS)[1]
            ceiling = 6 * gib if maximum == resource.RLIM_INFINITY else min(maximum, 6 * gib)
            resource.setrlimit(resource.RLIMIT_AS, (min(gib, ceiling), ceiling))
            data = resource.getrlimit(resource.RLIMIT_DATA)[1]
            limit = gib if data == resource.RLIM_INFINITY else min(gib, data)
            resource.setrlimit(resource.RLIMIT_DATA, (limit, limit))
        else:
            resource.setrlimit(resource.RLIMIT_AS, (gib, gib))
        resource.setrlimit(resource.RLIMIT_CPU, (400, 400))

    def read_request(self, size: int, deadline: float) -> bytes:
        seconds = deadline - time.monotonic()
        if seconds <= 0:
            raise TimeoutError('Истёк срок чтения запроса.')
        self.request.settimeout(seconds)
        return self.rfile.read1(size)

    # Ответ хука: ok — записано и опубликовано; partial — запись в upstream
    # подтверждена, но новая копия не опубликована (код задания 5); failed —
    # ничего не записано или исход неизвестен.
    PROBE = 256
    REPLIES: ClassVar[dict[int, bytes]] = {
        0: b'ok\n', 10: b'queued\n', 5: b'partial\n', 7: b'work\n', 8: b'branch\n', PROBE: b'ready\n',
    }

    def publish(self) -> bytes:
        return self.REPLIES.get(self.receive(), b'failed\n')

    def receive(self) -> int:
        """Код задания публикации; -1 — запрос отклонён до запуска задания."""
        deadline = time.monotonic() + 30
        line = bytearray()
        for _ in range(1024):
            char = self.read_request(1, deadline)
            if char == b'\n':
                break
            if not char:
                return -1
            line += char
        else:
            return -1
        if line == b'ping':
            return self.PROBE
        probe = re.fullmatch(rb'(access) (repo-[0-9]{2,9}) (view-[a-zA-Z0-9]{10})', line)
        if not probe:
            probe = re.fullmatch(rb'(projection-access) ([a-z][a-z0-9-]{0,31}) (view-[a-zA-Z0-9]{10}) ([0-9a-f]{64})',
                                 line)
        if probe:
            if not self.server.slots.acquire(timeout=3):
                return -1
            try:
                status = self.run_job([*self.server.command, *(value.decode() for value in probe.groups())])
                return self.PROBE if status == 0 else -1
            finally:
                self.server.slots.release()
        header = json.loads(line)
        base = {'generation', 'old', 'new', 'size'}
        if not isinstance(header, dict) or set(header) not in (base, base | {'project'}, base | {'project', 'branch'}):
            return -1
        generation, old, new, size = (header[key] for key in ('generation', 'old', 'new', 'size'))
        # Проект каталога шлюз называет нейтральным алиасом. Право записи в
        # него хост проверяет заново, здесь проверяется только форма.
        project = header.get('project')
        if 'project' in header and (not isinstance(project, str) or not self.ALIAS.fullmatch(project)):
            return -1
        branch = header.get('branch', 'work')
        if not isinstance(branch, str) or not re.fullmatch(r'[a-zA-Z0-9][a-zA-Z0-9_./-]{0,119}', branch):
            return -1
        if not isinstance(generation, str) or not re.fullmatch(r'view-[a-zA-Z0-9]{10}', generation):
            return -1
        if not all(isinstance(oid, str) and re.fullmatch(r'[a-f0-9]{40}', oid) for oid in (old, new)):
            return -1
        if type(size) is not int or not 0 < size <= self.MAX_BYTES:
            return -1
        with tempfile.NamedTemporaryFile(dir=self.server.scratch) as pack:
            remaining = size
            while remaining:
                data = self.read_request(min(remaining, 65536), deadline)
                if not data:
                    return -1
                pack.write(data)
                remaining -= len(data)
            if self.read_request(1, deadline):
                return -1
            pack.flush()
            if not self.server.slots.acquire(timeout=60):
                return -1
            try:
                scanner = False
                if project:
                    # Отдельный предел адресов нужен лишь для push в проект
                    # со сканером. Разрешение на push проверяет сам каталог.
                    manifest = Path(self.server.scratch).parent / 'git-host-public' / 'projects.json'
                    entry = json.loads(manifest.read_bytes())['projects'][project]
                    scanner = isinstance(entry, dict) and 'projection' in entry
                return self.run_job([*self.server.command, generation, old, new, pack.name,
                                     *([project, branch] if project else [])], scanner)
            finally:
                self.server.slots.release()

    def run_job(self, command: list[str], scanner: bool = False) -> int:
        with subprocess.Popen(
            command, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, start_new_session=True,
            # Docker Compose проверяет том под тем же лимитом адресного пространства, что и Git.
            env={**os.environ, 'MALLOC_ARENA_MAX': '2', 'GOMAXPROCS': '2'},
            preexec_fn=partial(self.limit_job, scanner),
        ) as process:
            self.server.track(process.pid, True)
            try:
                return process.wait(timeout=520)
            except (subprocess.TimeoutExpired, KeyboardInterrupt):
                try:
                    os.killpg(process.pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
                raise
            finally:
                self.server.track(process.pid, False)


class PushServer(socketserver.ThreadingMixIn, socketserver.UnixStreamServer):
    """Один обработчик на ВМ принимает публикации всех её проектов.

    Запросы обслуживаются параллельно, не больше JOBS заданий сразу: долгая
    публикация в один проект не задерживает другой. Публикации в один проект
    упорядочивает блокировка его хранилища на хосте. При остановке
    обработчика незавершённые задания прерываются целиком.
    """

    JOBS = 4
    request_queue_size = 8
    daemon_threads = True

    def __init__(self, address: str, scratch: Path, command: list[str]) -> None:
        self.scratch = scratch
        self.command = command
        self.slots = threading.BoundedSemaphore(self.JOBS)
        self.active: set[int] = set()
        self.active_lock = threading.Lock()
        super().__init__(address, PushRequest)

    def track(self, group: int, running: bool) -> None:
        with self.active_lock:
            (self.active.add if running else self.active.discard)(group)

    def stop_jobs(self) -> None:
        with self.active_lock:
            groups = list(self.active)
        for group in groups:
            try:
                os.killpg(group, signal.SIGKILL)
            except ProcessLookupError:
                pass


if __name__ == '__main__':
    parser = argparse.ArgumentParser()
    parser.add_argument('socket', type=Path)
    parser.add_argument('scratch', type=Path)
    parser.add_argument('manage', type=Path)
    args = parser.parse_args()
    os.umask(0o077)
    signal.signal(signal.SIGTERM, signal.default_int_handler)
    os.chdir(args.socket.parent)
    args.socket.unlink(missing_ok=True)
    try:
        with PushServer(args.socket.name, args.scratch, ['bash', str(args.manage), 'vm-git-host-receive']) as worker:
            print('Обработчик публикации Git запущен. Для остановки нажмите Ctrl+C.', flush=True)
            try:
                worker.serve_forever()
            finally:
                worker.stop_jobs()
    except KeyboardInterrupt:
        pass
    finally:
        args.socket.unlink(missing_ok=True)
