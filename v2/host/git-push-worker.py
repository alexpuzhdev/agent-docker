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
from pathlib import Path


class PushRequest(socketserver.StreamRequestHandler):
    MAX_BYTES = 256 * 1024 * 1024
    ALIAS = re.compile(r'[a-z](?:[a-z0-9-]{0,30}[a-z0-9])?')

    def handle(self) -> None:
        try:
            self.wfile.write(b'ok\n' if self.publish() else b'failed\n')
        except (OSError, ValueError, KeyError, subprocess.SubprocessError):
            try:
                self.wfile.write(b'failed\n')
            except OSError:
                return

    @staticmethod
    def limit_job() -> None:
        resource.setrlimit(resource.RLIMIT_AS, (1024 * 1024 * 1024,) * 2)
        resource.setrlimit(resource.RLIMIT_CPU, (400, 400))

    def read_request(self, size: int, deadline: float) -> bytes:
        seconds = deadline - time.monotonic()
        if seconds <= 0:
            raise TimeoutError('Истёк срок чтения запроса.')
        self.request.settimeout(seconds)
        return self.rfile.read1(size)

    def publish(self) -> bool:
        deadline = time.monotonic() + 30
        line = bytearray()
        for _ in range(1024):
            char = self.read_request(1, deadline)
            if char == b'\n':
                break
            if not char:
                return False
            line += char
        else:
            return False
        header = json.loads(line)
        base = {'generation', 'old', 'new', 'size'}
        if not isinstance(header, dict) or set(header) not in (base, base | {'project'}):
            return False
        generation, old, new, size = (header[key] for key in ('generation', 'old', 'new', 'size'))
        # Проект каталога шлюз называет нейтральным алиасом. Право записи в
        # него хост проверяет заново, здесь проверяется только форма.
        project = header.get('project')
        if 'project' in header and (not isinstance(project, str) or not self.ALIAS.fullmatch(project)):
            return False
        if not isinstance(generation, str) or not re.fullmatch(r'view-[a-zA-Z0-9]{10}', generation):
            return False
        if not all(isinstance(oid, str) and re.fullmatch(r'[a-f0-9]{40}', oid) for oid in (old, new)):
            return False
        if type(size) is not int or not 0 < size <= self.MAX_BYTES:
            return False
        with tempfile.NamedTemporaryFile(dir=self.server.scratch) as pack:
            remaining = size
            while remaining:
                data = self.read_request(min(remaining, 65536), deadline)
                if not data:
                    return False
                pack.write(data)
                remaining -= len(data)
            if self.read_request(1, deadline):
                return False
            pack.flush()
            if not self.server.slots.acquire(timeout=60):
                return False
            try:
                return self.run_job([*self.server.command, generation, old, new, pack.name,
                                     *([project] if project else [])])
            finally:
                self.server.slots.release()

    def run_job(self, command: list[str]) -> bool:
        with subprocess.Popen(
            command, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, start_new_session=True,
            preexec_fn=self.limit_job,
        ) as process:
            self.server.track(process.pid, True)
            try:
                return process.wait(timeout=520) == 0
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
            print('Публикация в work включена. Для остановки нажмите Ctrl+C.', flush=True)
            try:
                worker.serve_forever()
            finally:
                worker.stop_jobs()
    except KeyboardInterrupt:
        pass
    finally:
        args.socket.unlink(missing_ok=True)
