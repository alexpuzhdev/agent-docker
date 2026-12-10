"""Подставной GitLab/GitHub для тестов: smart HTTP Git поверх HTTPS.

У каждого форжа свой частный CA и сертификат сервера для localhost, свои
токены с правами на чтение и запись по репозиториям и защищённые ветки.
Режимы изображают поведение провайдера: временную ошибку 503, разовый или
постоянный отказ 403 и зависшее соединение. Настоящих адресов и ключей здесь
нет: адрес провайдера в тестах переписывается на этот сервер через insteadOf.
"""

import base64
import datetime
import http.server
import ipaddress
import os
import shutil
import ssl
import subprocess
import threading
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import unquote, urlsplit

from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import NameOID

HTTP_BACKEND = Path('/usr/lib/git-core/git-http-backend')


class TestAuthority:
    """Частный CA и сертификат сервера localhost, подписанный им."""

    def __init__(self, directory: Path, name: str) -> None:
        directory.mkdir(parents=True, exist_ok=True)
        now = datetime.datetime.now(datetime.timezone.utc)
        ca_key = ec.generate_private_key(ec.SECP256R1())
        ca_name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, f'Test CA {name}')])
        ca = (x509.CertificateBuilder().subject_name(ca_name).issuer_name(ca_name)
              .public_key(ca_key.public_key()).serial_number(x509.random_serial_number())
              .not_valid_before(now - datetime.timedelta(days=1)).not_valid_after(now + datetime.timedelta(days=2))
              .add_extension(x509.BasicConstraints(ca=True, path_length=0), critical=True)
              .add_extension(x509.KeyUsage(digital_signature=True, key_cert_sign=True, crl_sign=True,
                                           content_commitment=False, key_encipherment=False, data_encipherment=False,
                                           key_agreement=False, encipher_only=False, decipher_only=False),
                             critical=True)
              .sign(ca_key, hashes.SHA256()))
        key = ec.generate_private_key(ec.SECP256R1())
        server = (x509.CertificateBuilder()
                  .subject_name(x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, 'localhost')]))
                  .issuer_name(ca_name).public_key(key.public_key()).serial_number(x509.random_serial_number())
                  .not_valid_before(now - datetime.timedelta(days=1)).not_valid_after(now + datetime.timedelta(days=2))
                  .add_extension(x509.SubjectAlternativeName([
                      x509.DNSName('localhost'), x509.IPAddress(ipaddress.ip_address('127.0.0.1'))]), critical=False)
                  .add_extension(x509.BasicConstraints(ca=False, path_length=None), critical=True)
                  .sign(ca_key, hashes.SHA256()))
        self.ca_pem = ca.public_bytes(serialization.Encoding.PEM).decode()
        self.ca_path = directory / 'ca.pem'
        self.ca_path.write_text(self.ca_pem)
        self.cert_path = directory / 'server.pem'
        self.cert_path.write_bytes(server.public_bytes(serialization.Encoding.PEM))
        self.key_path = directory / 'server.key'
        self.key_path.write_bytes(key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                                                    serialization.NoEncryption()))


@dataclass
class Access:
    read: set[str] = field(default_factory=set)
    write: set[str] = field(default_factory=set)


class ForgeHandler(http.server.BaseHTTPRequestHandler):
    server: 'ForgeServer'
    protocol_version = 'HTTP/1.1'

    def log_message(self, *arguments: object) -> None:
        pass

    def do_GET(self) -> None:
        self.serve()

    def do_POST(self) -> None:
        self.serve()

    def reject(self, status: int) -> None:
        self.send_response(status)
        if status == 401:
            self.send_header('WWW-Authenticate', 'Basic realm="forge"')
        self.send_header('Content-Length', '0')
        self.end_headers()
        self.drain()

    def drain(self) -> None:
        length = int(self.headers.get('Content-Length') or 0)
        if length:
            self.rfile.read(length)
        elif self.headers.get('Transfer-Encoding', '').lower() == 'chunked':
            self.read_chunked()
        self.close_connection = True

    def read_chunked(self) -> bytes:
        data = bytearray()
        while True:
            size = int(self.rfile.readline().split(b';', 1)[0].strip(), 16)
            if size == 0:
                while self.rfile.readline() not in (b'\r\n', b'\n', b''):
                    pass
                return bytes(data)
            data += self.rfile.read(size)
            self.rfile.readline()

    def token(self) -> str | None:
        header = self.headers.get('Authorization', '')
        if not header.startswith('Basic '):
            return None
        try:
            _, _, password = base64.b64decode(header[6:]).decode().partition(':')
        except ValueError:
            return None
        return password or None

    def serve(self) -> None:
        forge = self.server.forge
        parts = urlsplit(self.path)
        path = unquote(parts.path)
        writing = path.endswith('/git-receive-pack') or 'service=git-receive-pack' in parts.query
        repository = path.split('.git/', 1)[0].lstrip('/') if '.git/' in path else ''
        token = self.token()
        forge.log(repository, token, writing, self.command)
        mode = forge.repository_modes.get(repository) or forge.take_mode()
        if mode == 'hang':
            forge.release.wait(120)
            self.close_connection = True
            return
        if mode == 'error':
            return self.reject(503)
        if mode == 'deny':
            return self.reject(403)
        access = forge.access.get(repository)
        if access is None or token is None:
            return self.reject(401 if token is None else 404)
        allowed = access.write if writing else access.read | access.write
        if token not in allowed:
            return self.reject(403)
        if self.headers.get('Transfer-Encoding', '').lower() == 'chunked':
            body = self.read_chunked()
        else:
            body = self.rfile.read(int(self.headers.get('Content-Length') or 0))
        environment = {
            'PATH': os.environ['PATH'], 'GIT_PROJECT_ROOT': str(forge.root), 'GIT_HTTP_EXPORT_ALL': '1',
            'PATH_INFO': path, 'QUERY_STRING': parts.query, 'REQUEST_METHOD': self.command,
            'CONTENT_TYPE': self.headers.get('Content-Type', ''), 'CONTENT_LENGTH': str(len(body)),
            'REMOTE_USER': 'agent', 'REMOTE_ADDR': '127.0.0.1', 'GIT_CONFIG_NOSYSTEM': '1',
            'GIT_CONFIG_GLOBAL': os.devnull, 'HOME': str(forge.root),
        }
        if self.headers.get('Content-Encoding'):
            environment['HTTP_CONTENT_ENCODING'] = self.headers['Content-Encoding']
        if self.headers.get('Git-Protocol'):
            environment['GIT_PROTOCOL'] = self.headers['Git-Protocol']
        result = subprocess.run([str(HTTP_BACKEND)], input=body, env=environment, capture_output=True, timeout=120)
        head, _, payload = result.stdout.partition(b'\r\n\r\n')
        status = 200
        headers = []
        for line in head.decode('latin-1').split('\r\n'):
            name, _, value = line.partition(':')
            if name.lower() == 'status':
                status = int(value.strip().split()[0])
            elif name:
                headers.append((name, value.strip()))
        self.send_response(status)
        for name, value in headers:
            self.send_header(name, value)
        self.send_header('Content-Length', str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)


class ForgeServer(http.server.ThreadingHTTPServer):
    daemon_threads = True

    def __init__(self, forge: 'FakeForge') -> None:
        self.forge = forge
        super().__init__(('127.0.0.1', 0), ForgeHandler)

    def handle_error(self, request: object, client_address: object) -> None:
        """Обрыв TLS клиентом без доверия к CA — ожидаемая часть тестов."""


class FakeForge:
    """Подставной провайдер с репозиториями, токенами и режимами отказа."""

    def __init__(self, work: Path, name: str) -> None:
        self.root = work / f'forge-{name}' / 'repos'
        self.root.mkdir(parents=True)
        self.authority = TestAuthority(work / f'forge-{name}' / 'tls', name)
        self.access: dict[str, Access] = {}
        self.requests: list[tuple[str, str | None, bool, str]] = []
        self.lock = threading.Lock()
        self.mode = 'ok'
        self.mode_count = 0
        # Режим отказа одного репозитория: остальные на том же сервере работают.
        self.repository_modes: dict[str, str] = {}
        self.release = threading.Event()
        self.server = ForgeServer(self)
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        context.load_cert_chain(self.authority.cert_path, self.authority.key_path)
        self.server.socket = context.wrap_socket(self.server.socket, server_side=True)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()

    @property
    def base(self) -> str:
        return f'https://localhost:{self.server.server_address[1]}'

    def close(self) -> None:
        self.release.set()
        self.server.shutdown()
        self.server.server_close()

    def set_mode(self, mode: str, count: int = 0) -> None:
        """ok, error (503), deny (403) или hang; count > 0 — только на столько запросов."""
        with self.lock:
            self.mode, self.mode_count = mode, count
            if mode != 'hang':
                self.release.set()
            else:
                self.release.clear()

    def set_repository_mode(self, repository: str, mode: str) -> None:
        """error или deny только для одного репозитория; ok снимает режим."""
        with self.lock:
            if mode == 'ok':
                self.repository_modes.pop(repository, None)
            else:
                self.repository_modes[repository] = mode

    def take_mode(self) -> str:
        with self.lock:
            mode = self.mode
            if self.mode_count:
                self.mode_count -= 1
                if self.mode_count == 0:
                    self.mode = 'ok'
            return mode

    def log(self, repository: str, token: str | None, writing: bool, method: str) -> None:
        with self.lock:
            self.requests.append((repository, token, writing, method))

    def repository(self, name: str, read: set[str], write: set[str], git_env: dict[str, str],
                   files: dict[str, str], branches: tuple[str, ...] = ()) -> Path:
        bare = self.root / f'{name}.git'
        bare.parent.mkdir(parents=True, exist_ok=True)
        run = lambda *arguments, cwd=None: subprocess.run(  # noqa: E731
            ['git', *arguments], cwd=cwd, env=git_env, check=True, capture_output=True)
        run('init', '-q', '--bare', '--initial-branch=main', str(bare))
        run('-C', str(bare), 'config', 'http.receivepack', 'true')
        seed = bare.parent / f'seed-{bare.stem}'
        run('init', '-q', '--initial-branch=main', str(seed))
        for path, content in files.items():
            target = seed / path
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(content)
        run('-C', str(seed), 'add', '-A')
        run('-C', str(seed), 'commit', '-qm', 'Внутреннее сообщение владельца')
        run('-C', str(seed), 'push', '-q', str(bare), 'main', *[f'main:{branch}' for branch in branches])
        shutil.rmtree(seed)
        self.access[name] = Access(set(read), set(write))
        return bare

    def protect(self, bare: Path, branch: str) -> None:
        """Защищённая ветка: сервер отклоняет push в неё, как правило ветки у провайдера."""
        hook = bare / 'hooks' / 'pre-receive'
        hook.parent.mkdir(exist_ok=True)
        hook.write_text('#!/bin/sh\nwhile read old new ref; do\n'
                        f'  if [ "$ref" = "refs/heads/{branch}" ]; then echo "branch is protected" >&2; exit 1; fi\n'
                        'done\n')
        hook.chmod(0o755)

    def unprotect(self, bare: Path) -> None:
        (bare / 'hooks' / 'pre-receive').unlink(missing_ok=True)

    def used_tokens(self, repository: str, writing: bool | None = None) -> set[str | None]:
        with self.lock:
            return {token for name, token, write, _ in self.requests
                    if name == repository and (writing is None or write == writing)}
