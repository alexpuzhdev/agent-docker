import argparse
import ctypes
import fnmatch
import hashlib
import importlib.util
import json
import os
import re
import resource
import select
import signal
import struct
import subprocess
import time
import sys
import tempfile
import zlib
from collections import Counter
from collections.abc import Generator
from contextlib import closing
from dataclasses import dataclass, field, replace
from itertools import islice
from pathlib import Path
from typing import Callable, Protocol
from urllib.parse import unquote, urlsplit


MAX_BLOB_BYTES = 2 * 1024 * 1024
# Sphinx objects.inv: четыре строки заголовка текстом, остальное сжато zlib.
# Сжатая часть без байта 0 раньше проверялась как текст без распаковки, и
# маркер внутри неё был не виден. Лимиты — как у прототипа разбора
# нетекстовых файлов (audit_inspect.Limits): один поток до 16 МиБ, степень
# сжатия до 200:1.
SPHINX_INVENTORY = b'# Sphinx inventory version'
MAX_INFLATED_BYTES = 16 * 1024 * 1024
MAX_INFLATE_RATIO = 200
# Нетекстовые форматы, которые разбирает audit_inspect.py (TTF/OTF/TTC, PNG,
# ICO, DOCX): версия до 16 МиБ читается и разбирается в отдельном процессе с
# лимитами памяти, времени и дескрипторов. Разбор недоверенного содержимого
# (в том числе push гостя) не выполняется в процессе аудита.
MAX_BINARY_BYTES = 16 * 1024 * 1024
INSPECTOR = Path(__file__).resolve().with_name('audit_inspect.py')
INSPECT_TIMEOUT = 30                        # ожидание и процессорное время на одну версию, с
INSPECT_MEMORY = 1024 * 1024 * 1024         # адресное пространство процесса разбора
MAX_RESPONSE_BYTES = 64 * 1024 * 1024       # ответ процесса разбора на одну версию
INSPECT_RECYCLE = 500                       # версий на один процесс, затем перезапуск
# Причины пропуска для отчёта и интерфейса. Любой пропуск блокирует публикацию.
SKIP_REASONS = {
    'binary': 'двоичный формат не поддерживается проверкой',
    'too-large': 'версия больше лимита проверки, содержимое не читалось',
    'inventory-corrupt': 'Sphinx objects.inv повреждён',
    'inventory-too-large': 'Sphinx objects.inv распаковывается больше лимита',
    'inventory-unsupported': 'неизвестная версия Sphinx objects.inv',
    'visual-review': 'видимое содержимое (пиксели, картинки во вложениях) не проверяется автоматически',
    'unsupported': 'формат или вложение не поддерживается проверкой',
    'parse-error': 'файл не разбирается как заявленный формат',
    'limit-exceeded': 'превышен лимит распаковки, частей или вложенности',
    'encrypted': 'зашифрованное содержимое нельзя проверить',
    'trailing-data': 'данные после конца формата (возможен файл-полиглот)',
    'active-content': 'макросы, ActiveX или встроенные объекты',
    'inspect-failed': 'разбор прерван: превышено время или память, или сбой разборщика',
}
HEX_ID = re.compile(rb'[a-f0-9]{40,64}')
SECRET_PATTERNS = {
    'access-token': re.compile(
        r'\b(?:glpat-[\w.-]{12,}|gh[pousr]_[A-Za-z0-9]{20,}|github_pat_[A-Za-z0-9_]{20,}'
        r'|sk-ant-[\w-]{20,}|(?:AKIA|ASIA)[A-Z0-9]{16})\b'
    ),
    'private-key': re.compile(r'-----BEGIN (?:[A-Z0-9 ]+ )?PRIVATE KEY-----'),
}

URL_CREDENTIALS = re.compile(r"""https?://[^\s/:"']+:(?P<password>[^\s/"']+?)@""", re.IGNORECASE)
ENV_REFERENCE = re.compile(r'\$(?:[A-Za-z_][A-Za-z0-9_]*|\{[A-Za-z_][A-Za-z0-9_]*\})')
# Публичный хост провайдера, упоминание которого не блокирует публикацию
# (решение владельца): только github.com и только для назначения на нём.
PUBLIC_PROVIDER_HOSTS = {'github': ('https://github.com', 'github.com')}
# Символы, которые продолжают ссылку: всё, кроме пробелов, кавычек и скобок.
LINK_CHARS = r'[^\s\'"<>()\[\]{}`|]'
# Граница учётной части ссылки перед @хостом.
USERINFO_STOP = re.compile(r'[\s\'"<>()\[\]{}`|/@]')
# Находки, которые попадают в отчёт, но публикацию не останавливают.
ALLOWED_RULES = frozenset({'url-credentials-template', 'public-provider-host'})


@dataclass(frozen=True)
class Revision:
    path: str
    commit: str


class AuditRepository(Protocol):
    def heads(self) -> dict[str, str]:
        ...

    def authors(self) -> list[str]:
        ...

    def versions(self) -> tuple[int, dict[str, list[Revision]]]:
        ...

    def blobs(self, objects: list[str]) -> Generator[tuple[str, bytes | None, str, dict | None], None, None]:
        """(oid, текст для построчной проверки или None, причина пропуска,
        результат разбора нетекстового формата или None)."""
        ...

    def tip_files(self) -> tuple[dict[str, str], dict[str, bytes]]:
        """Пути выдаваемых веток → oid и содержимое небольших текстовых файлов."""
        ...


class VisualApprovals:
    """Подтверждения визуальной проверки проекта (visual-approvals.json в приватной
    части хранилища). Подтверждение снимает только пропуск visual-review одной
    картинки: точный путь, SHA-256 содержимого файла, часть и SHA-256 самой
    картинки, проект (идентификатор хранилища). Строгий разбор: любое отклонение
    формата — ошибка, публикация отклоняется."""

    VERSION = 1
    APPROVAL = frozenset({'store', 'path', 'sha256', 'part', 'partSha256', 'reason', 'approvedAt', 'operator',
                          'note'})
    DECISION = frozenset({'action', 'store', 'path', 'sha256', 'part', 'partSha256', 'reason', 'at', 'operator',
                          'note'})
    DIGEST = re.compile(r'[0-9a-f]{64}')

    @classmethod
    def empty(cls) -> dict[str, object]:
        return {'version': cls.VERSION, 'approvals': [], 'decisions': []}

    @staticmethod
    def key(item: dict[str, object]) -> tuple[str, str, str, str]:
        return str(item['path']), str(item['sha256']), str(item['part']), str(item['partSha256'])

    @classmethod
    def check_entry(cls, item: object, fields: frozenset[str], store: str) -> dict[str, object]:
        if not isinstance(item, dict) or set(item) != fields:
            raise ValueError('Запись подтверждения имеет неверные поля.')
        text = {name: item[name] for name in fields}
        if not all(isinstance(value, str) and value and len(value) <= 1024 and value.isprintable()
                   for value in text.values()):
            raise ValueError('Запись подтверждения содержит некорректное значение.')
        if text['store'] != store:
            raise ValueError('Подтверждение относится к другому проекту.')
        if text['reason'] != 'visual-review':
            raise ValueError('Подтверждать можно только визуальную проверку.')
        if not cls.DIGEST.fullmatch(str(text['sha256'])) or not cls.DIGEST.fullmatch(str(text['partSha256'])):
            raise ValueError('Некорректная контрольная сумма в подтверждении.')
        if 'action' in text and text['action'] not in ('approve', 'revoke'):
            raise ValueError('Некорректное решение в журнале подтверждений.')
        return item

    @classmethod
    def parse(cls, raw: bytes, store: str) -> dict[str, object]:
        if not re.fullmatch(r'[0-9a-f]{16}', store):
            raise ValueError('Некорректный проект.')
        document = json.loads(raw)
        if not isinstance(document, dict) or set(document) != {'version', 'approvals', 'decisions'} or \
                document['version'] != cls.VERSION or not isinstance(document['approvals'], list) or \
                not isinstance(document['decisions'], list):
            raise ValueError('Файл подтверждений имеет неверный формат.')
        for item in document['approvals']:
            cls.check_entry(item, cls.APPROVAL, store)
        for item in document['decisions']:
            cls.check_entry(item, cls.DECISION, store)
        keys = [cls.key(item) for item in document['approvals']]
        if len(keys) != len(set(keys)):
            raise ValueError('Повторяющиеся подтверждения.')
        return document

    @classmethod
    def load(cls, path: Path | None, store: str) -> frozenset[tuple[str, str, str, str]]:
        if path is None or not path.exists():
            return frozenset()
        return frozenset(cls.key(item) for item in cls.parse(path.read_bytes(), store)['approvals'])


class InspectFailure(Exception):
    pass


class InspectorPool:
    """Один процесс разбора на запуск аудита: версии передаются по очереди.

    Лимиты на каждую версию: запрос до max_request, ответ до max_response,
    ожидание и процессорное время до timeout, память процесса до memory. Если
    процесс завис, упал, ответил не по протоколу или превысил лимит, текущая
    версия получает блокирующий пропуск inspect-failed, процесс убивается
    вместе с группой, а следующая версия запускает новый. Процесс завершается
    при закрытии пула (конец или отмена аудита) и при гибели родителя
    (PR_SET_PDEATHSIG).
    """

    def __init__(self, command: list[str] | None = None, timeout: float = INSPECT_TIMEOUT,
                 memory: int = INSPECT_MEMORY, max_request: int = MAX_BINARY_BYTES,
                 max_response: int = MAX_RESPONSE_BYTES, recycle: int = INSPECT_RECYCLE) -> None:
        self.timeout = timeout
        self.memory = memory
        self.max_request = max_request
        self.max_response = max_response
        self.recycle = recycle
        self.command = command or [sys.executable, '-I', '-B', str(INSPECTOR), '--serve',
                                   '--max-request', str(max_request), '--cpu-per-file', str(max(1, int(timeout)))]
        self.process: subprocess.Popen[bytes] | None = None
        self.served = 0
        self.sequence = 0
        self.starts = 0

    @staticmethod
    def load_module() -> object:
        """audit_inspect.py из того же каталога: определение формата и извлечение
        части в процессе аудита (сам разбор — в отдельном процессе)."""
        spec = importlib.util.spec_from_file_location('atrice_audit_inspect', INSPECTOR)
        assert spec and spec.loader
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        return module

    @classmethod
    def inspect_once(cls, data: bytes, timeout: float = INSPECT_TIMEOUT, memory: int = INSPECT_MEMORY) -> dict:
        """Разбор одной версии отдельным пулом (для проверок вне аудита)."""
        with cls(timeout=timeout, memory=memory) as pool:
            return pool.inspect(data)

    def __enter__(self) -> 'InspectorPool':
        return self

    def __exit__(self, *_: object) -> None:
        self.close()

    def start(self) -> None:
        parent = os.getpid()
        seconds = max(1, int(self.timeout))
        memory, recycle = self.memory, self.recycle

        def lower(kind: int, soft: int, hard: int) -> None:
            # Только понижение: задание публикации (git-push-worker) уже
            # ограничивает память и процессорное время, а поднять унаследованный
            # жёсткий лимит нельзя — setrlimit отказал бы и сорвал весь аудит.
            _, inherited = resource.getrlimit(kind)
            if inherited != resource.RLIM_INFINITY:
                hard = min(hard, inherited)
            resource.setrlimit(kind, (min(soft, hard), hard))

        def limit() -> None:
            # Гибель родителя (в том числе SIGKILL) завершает процесс разбора.
            try:
                ctypes.CDLL(None, use_errno=True).prctl(1, signal.SIGKILL)  # PR_SET_PDEATHSIG
            except (OSError, AttributeError):
                pass
            if os.getppid() != parent:
                os._exit(1)
            lower(resource.RLIMIT_AS, memory, memory)
            lower(resource.RLIMIT_CPU, seconds, seconds * (recycle + 1))
            lower(resource.RLIMIT_NOFILE, 16, 16)
            lower(resource.RLIMIT_FSIZE, 0, 0)

        self.process = subprocess.Popen(self.command, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                        stderr=subprocess.DEVNULL, preexec_fn=limit, cwd='/',
                                        start_new_session=True, env={'PATH': '/usr/bin:/bin', 'LC_ALL': 'C.UTF-8'})
        assert self.process.stdin is not None and self.process.stdout is not None
        os.set_blocking(self.process.stdin.fileno(), False)
        os.set_blocking(self.process.stdout.fileno(), False)
        self.served = 0
        self.starts += 1

    def close(self) -> None:
        process, self.process = self.process, None
        if process is None:
            return
        try:
            os.killpg(process.pid, signal.SIGKILL)
        except (ProcessLookupError, PermissionError):
            pass
        process.wait()
        for stream in (process.stdin, process.stdout):
            if stream is not None:
                try:
                    stream.close()
                except OSError:
                    pass

    def inspect(self, data: bytes) -> dict:
        kind = INSPECT.BlobInspector.detect(data)  # type: ignore[attr-defined]
        failed = {'kind': kind, 'texts': [], 'extraRules': [], 'facts': {}}
        if len(data) > self.max_request:
            return {**failed, 'skips': [{'code': 'inspect-failed', 'part': '', 'detail': 'запрос больше лимита'}]}
        if self.process is None or self.process.poll() is not None or self.served >= self.recycle:
            self.close()
            try:
                self.start()
            except (OSError, ValueError, subprocess.SubprocessError):
                # Блокируется эта версия с причиной, а не весь аудит общим отказом.
                self.close()
                return {**failed, 'skips': [{'code': 'inspect-failed', 'part': '',
                                             'detail': 'процесс разбора не запустился'}]}
        self.sequence += 1
        try:
            report = self.exchange(struct.pack('>QQ', len(data), self.sequence) + data)
        except InspectFailure as failure:
            self.close()
            return {**failed, 'skips': [{'code': 'inspect-failed', 'part': '', 'detail': str(failure)}]}
        self.served += 1
        return report

    def exchange(self, request: bytes) -> dict:
        assert self.process is not None and self.process.stdin is not None and self.process.stdout is not None
        writer, reader = self.process.stdin.fileno(), self.process.stdout.fileno()
        deadline = time.monotonic() + self.timeout
        sent = 0
        received = bytearray()
        expected: int | None = None
        while expected is None or len(received) < 8 + expected:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise InspectFailure('время разбора истекло')
            readable_fds, writable_fds, _ = select.select([reader], [writer] if sent < len(request) else [], [],
                                                          remaining)
            if writable_fds:
                try:
                    sent += os.write(writer, request[sent:sent + 65536])
                except (BrokenPipeError, BlockingIOError):
                    pass
            if readable_fds:
                try:
                    chunk = os.read(reader, 65536)
                except BlockingIOError:
                    continue
                if not chunk:
                    code = self.process.wait()
                    raise InspectFailure(f'процесс разбора завершился (код {code})')
                received += chunk
                if expected is None and len(received) >= 8:
                    expected = struct.unpack('>Q', received[:8])[0]
                    if expected > self.max_response:
                        raise InspectFailure('ответ больше лимита')
        if len(received) != 8 + expected or sent != len(request):
            raise InspectFailure('лишние данные в ответе процесса разбора')
        try:
            report = json.loads(bytes(received[8:]))
        except ValueError:
            raise InspectFailure('некорректный ответ процесса разбора') from None
        if not (isinstance(report, dict) and report.get('sequence') == self.sequence and
                isinstance(report.get('texts'), list) and isinstance(report.get('skips'), list) and
                isinstance(report.get('extraRules'), list)):
            raise InspectFailure('некорректный ответ процесса разбора')
        try:
            if os.read(reader, 1):
                raise InspectFailure('лишние данные в ответе процесса разбора')
        except BlockingIOError:
            pass
        return report


INSPECT = InspectorPool.load_module()


# Заголовок инвентаря Sphinx (sphinx.util.inventory): строки разделены \n,
# в версии 1 — три строки и записи текстом, в версии 2 — четыре строки и
# сжатые zlib записи. Другой заголовок — повреждённый файл или неизвестная
# версия: такой файл не проверяется как текст, а пропускается и блокирует.
INVENTORY_V1 = b'# Sphinx inventory version 1'
INVENTORY_V2 = b'# Sphinx inventory version 2'
INVENTORY_PROJECT = re.compile(rb'# Project: [^\x00-\x08\x0a-\x1f\x7f]*')
INVENTORY_VERSION = re.compile(rb'# Version: [^\x00-\x08\x0a-\x1f\x7f]*')
INVENTORY_ZLIB = b'# The remainder of this file is compressed using zlib.'
INVENTORY_TEXT = re.compile(rb'[^\x00-\x08\x0b-\x1f\x7f]*')


class BlobContent:
    """Текст версии файла для построчной проверки: обычный текст и Sphinx
    objects.inv (строгий заголовок v1/v2, распаковка с лимитами). Иначе —
    причина пропуска."""

    @staticmethod
    def readable(data: bytes) -> tuple[bytes | None, str]:
        """Содержимое версии для построчной проверки или None с причиной пропуска."""
        if data.startswith(SPHINX_INVENTORY):
            return BlobContent.sphinx_inventory(data)
        return (None, 'binary') if b'\0' in data else (data, '')

    @staticmethod
    def sphinx_inventory(data: bytes) -> tuple[bytes | None, str]:
        """Заголовок и записи инвентаря Sphinx для построчной проверки.

        Версия 1 — текст: строгий заголовок из трёх строк и записи без управляющих
        символов. Версия 2 — строгий заголовок из четырёх строк и цельный поток
        zlib в пределах лимитов, распакованные записи тоже текст. Любое
        отклонение — inventory-corrupt, другая версия — inventory-unsupported,
        распаковка больше лимита — inventory-too-large.
        """
        first = data.split(b'\n', 1)[0]
        if first == INVENTORY_V1:
            lines = data.split(b'\n', 3)
            if len(lines) < 4 or not BlobContent.header_valid(lines[1:3]):
                return None, 'inventory-corrupt'
            return (data, '') if BlobContent.inventory_text(lines[3]) else (None, 'inventory-corrupt')
        if first != INVENTORY_V2:
            # Известная версия с концом строки \r\n — повреждённый файл, не новая версия.
            known = first.rstrip(b'\r') in (INVENTORY_V1, INVENTORY_V2)
            return None, 'inventory-corrupt' if known else 'inventory-unsupported'
        lines = data.split(b'\n', 4)
        if len(lines) < 5 or not BlobContent.header_valid(lines[1:3]) or lines[3] != INVENTORY_ZLIB:
            return None, 'inventory-corrupt'
        compressed = lines[4]
        stream = zlib.decompressobj()
        try:
            body = stream.decompress(compressed, MAX_INFLATED_BYTES + 1)
        except zlib.error:
            return None, 'inventory-corrupt'
        if len(body) > MAX_INFLATED_BYTES or stream.unconsumed_tail:
            return None, 'inventory-too-large'
        if not stream.eof or stream.unused_data:
            return None, 'inventory-corrupt'
        if len(body) > 1024 * 1024 and len(body) > MAX_INFLATE_RATIO * len(compressed):
            return None, 'inventory-too-large'
        if not BlobContent.inventory_text(body):
            return None, 'inventory-corrupt'
        return b'\n'.join(lines[:4]) + b'\n' + body, ''

    @staticmethod
    def header_valid(lines: list[bytes]) -> bool:
        """Строки «# Project: …» и «# Version: …» в UTF-8 без управляющих символов."""
        return (len(lines) == 2 and INVENTORY_PROJECT.fullmatch(lines[0]) is not None and
                INVENTORY_VERSION.fullmatch(lines[1]) is not None and BlobContent.inventory_text(lines[0] + lines[1]))

    @staticmethod
    def inventory_text(data: bytes) -> bool:
        """Записи — UTF-8 без управляющих символов, кроме табуляции и перевода строки."""
        if INVENTORY_TEXT.fullmatch(data) is None:
            return False
        try:
            data.decode('utf-8')
        except UnicodeDecodeError:
            return False
        return True


class GitAuditRepository(AuditRepository):
    def __init__(self, path: Path, env: dict[str, str], revisions: str | None = None,
                 inspector: Callable[[], InspectorPool] = InspectorPool) -> None:
        self.inspector = inspector
        self.revisions = revisions or '--all'
        self.command = ['git', '-C', str(path)]
        self.env = env

    def heads(self) -> dict[str, str]:
        data = self.output('for-each-ref', '--format=%(refname:short) %(objectname)', 'refs/heads')
        return dict(line.split(' ', 1) for line in data.decode().splitlines())

    def authors(self) -> list[str]:
        with closing(self.records('log', '--all', '-z', '--format=format:%an <%ae>')) as authors:
            return sorted({author.decode(errors='replace') for author in authors if author})

    def versions(self) -> tuple[int, dict[str, list[Revision]]]:
        args = ('log', self.revisions, '--topo-order', '--reverse', '--format=%x00commit:%H',
                '--raw', '--root', '-m', '-r', '--no-renames', '--no-abbrev', '-z')
        found: dict[str, list[Revision]] = {}
        paths_seen: set[tuple[str, bytes]] = set()
        commits: set[str] = set()
        commit = ''
        with closing(self.records(*args)) as records:
            for record in records:
                record = record.lstrip(b'\n')
                if record.startswith(b'commit:'):
                    commit = record[7:].decode()
                    commits.add(commit)
                elif record.startswith(b':'):
                    _, mode, _, blob, _ = record.split()
                    path = next(records)
                    if mode not in (b'100644', b'100755', b'120000') or not HEX_ID.fullmatch(blob):
                        continue
                    oid = blob.decode()
                    key = (oid, path)
                    if key not in paths_seen:
                        paths_seen.add(key)
                        revision = Revision(path.decode('utf8', errors='backslashreplace'), commit)
                        found.setdefault(oid, []).append(revision)
        return len(commits), found

    def records(self, *args: str) -> Generator[bytes, None, None]:
        with subprocess.Popen([*self.command, *args], stdout=subprocess.PIPE,
                              stderr=subprocess.DEVNULL, env=self.env) as pipe:
            trailing = b''
            try:
                assert pipe.stdout is not None
                while chunk := pipe.stdout.read1(65536):
                    *records, trailing = (trailing + chunk).split(b'\0')
                    yield from records
                if trailing:
                    yield trailing
            except BaseException:
                pipe.kill()
                raise
            if pipe.wait() != 0:
                raise ValueError('Не удалось прочитать историю Git.')

    def object_headers(self, objects: list[str]) -> Generator[tuple[str, str], None, None]:
        remaining = iter(objects)
        while names := list(islice(remaining, 512)):
            queries = ''.join(oid + '\n' for oid in names).encode()
            summary = self.output('cat-file', '--batch-check', data=queries).decode().splitlines()
            if len(summary) != len(names):
                raise ValueError('Git вернул неполный список объектов.')
            yield from zip(names, summary)

    def raw_blobs(self, objects: list[str], limit: int) -> Generator[tuple[str, int, bytes | None], None, None]:
        """(oid, размер, содержимое или None, если версия больше limit)."""
        with subprocess.Popen(
            [*self.command, 'cat-file', '--batch'], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL, env=self.env,
        ) as pipe:
            try:
                assert pipe.stdin is not None and pipe.stdout is not None
                for oid, header in self.object_headers(objects):
                    actual, kind, size = header.split()
                    if actual != oid or kind != 'blob':
                        raise ValueError('Git вернул неожиданный объект.')
                    if int(size) > limit:
                        yield oid, int(size), None
                        continue
                    pipe.stdin.write((oid + '\n').encode())
                    pipe.stdin.flush()
                    if pipe.stdout.readline(160) != header.encode() + b'\n':
                        raise ValueError('Ответ Git по объекту изменился.')
                    data = pipe.stdout.read(int(size))
                    if len(data) != int(size) or pipe.stdout.read(1) != b'\n':
                        raise ValueError('Git вернул неполный объект.')
                    yield oid, int(size), data
            except BaseException:
                pipe.kill()
                raise
            pipe.stdin.close()
            if pipe.wait() != 0:
                raise ValueError('Не удалось прочитать объекты Git.')

    def blobs(self, objects: list[str]) -> Generator[tuple[str, bytes | None, str, dict | None], None, None]:
        # Пул закрывается и при отмене аудита: закрытие генератора или исключение.
        with self.inspector() as pool, closing(self.raw_blobs(objects, MAX_BINARY_BYTES)) as contents:
            for oid, _, data in contents:
                if data is None:
                    yield oid, None, 'too-large', None
                elif INSPECT.BlobInspector.detect(data) in INSPECT.SUPPORTED:  # type: ignore[attr-defined]
                    yield oid, None, '', {**pool.inspect(data), 'sha256': hashlib.sha256(data).hexdigest()}
                elif len(data) > MAX_BLOB_BYTES:
                    yield oid, None, 'too-large', None
                else:
                    yield oid, *BlobContent.readable(data), None

    def tip_files(self) -> tuple[dict[str, str], dict[str, bytes]]:
        paths: dict[str, str] = {}
        for head in self.heads().values():
            for record in self.output('ls-tree', '-r', '-z', head).split(b'\0'):
                if record:
                    meta, _, path = record.partition(b'\t')
                    if meta.split()[1] == b'blob':
                        paths.setdefault(path.decode('utf8', errors='backslashreplace'), meta.split()[2].decode())
        contents: dict[str, bytes] = {}
        with closing(self.raw_blobs(sorted(set(paths.values())), 1024 * 1024)) as blobs:
            for oid, _, data in blobs:
                if data is not None and b'\0' not in data:
                    contents[oid] = data
        return paths, {path: contents[oid] for path, oid in paths.items() if oid in contents}

    def output(self, *args: str, data: bytes | None = None) -> bytes:
        return subprocess.run(
            [*self.command, *args], input=data, capture_output=True, timeout=120,
            check=True, env=self.env,
        ).stdout


@dataclass(frozen=True)
class AuditRules:
    """Правила проверки зеркала.

    public_hosts — автоматически добавленный публичный хост провайдера
    (сейчас только github.com для назначения на github.com). Его упоминание
    не блокирует публикацию, пока оно публичное: в распознанной форме хоста,
    URL или scp-пути и без владельца нашего репозитория в поддомене или в
    сегментах пути. Иначе это обычная находка domain. Маркеры, токены и URL
    с учётными данными проверяются по всей строке как раньше; домен, который
    оператор сам указал в domains, исключения не получает.
    """

    domains: tuple[str, ...]
    markers: tuple[str, ...]
    ignored_paths: tuple[str, ...]
    assigned_token: str = field(repr=False)
    public_hosts: tuple[str, ...] = ()
    owner: str = field(default='', repr=False)

    @classmethod
    def load(cls, saved: object, settings: object) -> 'AuditRules':
        if not isinstance(saved, dict) or set(saved) - {'domains', 'markers', 'ignored_paths'}:
            raise ValueError('В правилах разрешены domains, markers и ignored_paths.')
        if not isinstance(settings, dict):
            raise ValueError('Некорректная настройка назначения репозитория.')
        values: dict[str, list[str]] = {}
        for key in ('domains', 'markers', 'ignored_paths'):
            items = saved.get(key, [])
            if not isinstance(items, list) or any(
                not isinstance(item, str) or not item.strip() or len(item) > 1024 for item in items
            ):
                raise ValueError(f'Поле {key} должно быть списком непустых строк.')
            values[key] = items
        user_domains = {item.casefold() for item in values['domains']}
        provider = settings.get('provider', 'github')
        origin = settings.get('origin', 'https://github.com')
        public_hosts: tuple[str, ...] = ()
        if isinstance(origin, str) and (host := urlsplit(origin).hostname):
            values['domains'].append(host)
            public = PUBLIC_PROVIDER_HOSTS.get(provider) if isinstance(provider, str) else None
            if public is not None and origin == public[0] and host == public[1] and host not in user_domains:
                public_hosts = (host,)
        project = settings.get('project', settings.get('repository'))
        owner = ''
        if isinstance(project, str) and '/' in project:
            values['markers'].append(project)
            owner = project.split('/', 1)[0].casefold()
        token = settings.get('token')
        return cls(
            tuple(sorted(set(item.casefold() for item in values['domains']))),
            tuple(sorted(set(item.casefold() for item in values['markers']))),
            tuple(values['ignored_paths']),
            token if isinstance(token, str) and len(token) >= 10 else '',
            public_hosts,
            owner,
        )

    def strict(self) -> 'AuditRules':
        """Правила для публикации: исключения по путям не действуют."""
        return replace(self, ignored_paths=())

    @staticmethod
    def blocking(rules: list[str]) -> list[str]:
        return [rule for rule in rules if rule not in ALLOWED_RULES]

    def public_mention(self, folded: str, host: str) -> bool:
        """Каждое вхождение host в строке — публичное упоминание.

        Разбирается вся ссылка вокруг хоста: учётная часть перед @, поддомены
        и хвост после хоста до конца ссылки — порт, путь (URL или scp-форма
        через :), query и fragment. Хвост декодируется из %XX и делится на
        слова по любым разделителям, поэтому ?, #, ;, &, = или кодирование не
        скрывают владельца нашего репозитория: он не должен встречаться ни в
        одной части ссылки. Хвост кончается перед следующим вхождением хоста,
        чтобы несколько ссылок подряд разбирались каждая отдельно.
        """
        pattern = re.compile(
            r'(?<![a-z0-9-])(?P<sub>\.?(?:[a-z0-9-]+\.)*)' + re.escape(host) +
            r'(?!\.?[a-z0-9-])(?P<tail>(?:(?!' + re.escape(host) + ')' + LINK_CHARS + r')*)')
        found = list(pattern.finditer(folded))
        if len(found) != folded.count(host):
            return False
        if not self.owner:
            return True
        for match in found:
            user = ''
            if folded[match.start() - 1:match.start()] == '@':
                window = folded[max(0, match.start() - 4097):match.start() - 1]
                user = USERINFO_STOP.split(window)[-1]
            parts = [match['sub'], match['tail'], user]
            if any(self.owner_in(part) for part in parts):
                return False
        return True

    def owner_in(self, part: str) -> bool:
        """Владелец — отдельное слово части ссылки, в том числе после %XX."""
        for _ in range(3):
            decoded = unquote(part)
            if decoded == part:
                break
            part = decoded
        part = part.casefold()
        if re.fullmatch(r'[a-z0-9_-]+', self.owner):
            return self.owner in re.split(r'[^a-z0-9_-]+', part)
        return self.owner in part

    def matches(self, text: str) -> list[str]:
        folded = text.casefold()
        result: list[str] = []
        if any(entry in folded for entry in self.domains if entry not in self.public_hosts):
            result.append('domain')
        else:
            for host in self.public_hosts:
                if host in folded:
                    result.append('public-provider-host' if self.public_mention(folded, host) else 'domain')
                    break
        if any(entry in folded for entry in self.markers):
            result.append('marker')
        result.extend(name for name, pattern in SECRET_PATTERNS.items() if pattern.search(text))
        if self.assigned_token and self.assigned_token in text:
            result.append('assigned-token')
        for match in URL_CREDENTIALS.finditer(text):
            rule = 'url-credentials-template' if ENV_REFERENCE.fullmatch(match['password']) else 'url-credentials'
            if rule not in result:
                result.append(rule)
        return result

    def safe_label(self, text: str) -> str:
        if self.assigned_token and self.assigned_token in text:
            return '[скрыто]'
        if URL_CREDENTIALS.search(text) or any(pattern.search(text) for pattern in SECRET_PATTERNS.values()):
            return '[скрыто]'
        return ''.join(char if char.isprintable() else '?' for char in text)


class MirrorAudit:
    PROJECT_CONTACT = re.compile(r"[\w.+-]@[\w.-]{1,253}\.[a-zA-Z]{2,63}(?=[\s>\"',;)]|$)")

    def __init__(self, git: AuditRepository, rules: AuditRules,
                 approvals: frozenset[tuple[str, str, str, str]] = frozenset()) -> None:
        self.git = git
        self.rules = rules
        self.approvals = approvals

    @staticmethod
    def references(path: str, tip_texts: dict[str, bytes]) -> list[str]:
        """Текстовые файлы выдаваемых веток, где упоминается путь или имя файла."""
        name = path.rsplit('/', 1)[-1].encode()
        return sorted(other for other, content in tip_texts.items()
                      if other != path and (path.encode() in content or name in content))

    def run(self) -> dict[str, object]:
        commits, versions = self.git.versions()
        findings: list[dict[str, object]] = []
        skipped: list[dict[str, str]] = []
        approved: list[dict[str, object]] = []
        visible = {
            oid: [item for item in locations if not any(
                fnmatch.fnmatchcase(item.path, mask) for mask in self.rules.ignored_paths
            )]
            for oid, locations in versions.items()
        }
        located: list[tuple[dict[str, object], str, str]] = []
        with closing(self.git.blobs([oid for oid, paths in visible.items() if paths])) as blobs:
            for oid, data, reason, inspection in blobs:
                line_matches: list[tuple[int, str, dict[str, str]]] = []
                contact_lines: list[int] = []
                skips: list[dict[str, str]] = []
                kind = ''
                if data is not None:
                    check_contacts = any(Path(item.path).name == 'pyproject.toml' for item in visible[oid])
                    for number, line in enumerate(data.decode('utf8', errors='replace').splitlines(), 1):
                        line_matches.extend((number, rule, {}) for rule in self.rules.matches(line))
                        if check_contacts and self.PROJECT_CONTACT.search(line):
                            contact_lines.append(number)
                elif inspection is not None:
                    kind = str(inspection.get('kind', ''))
                    for text in inspection['texts']:
                        where = {'part': self.rules.safe_label(str(text['part'])), 'object': oid}
                        for number, line in enumerate(str(text['text']).splitlines(), 1):
                            line_matches.extend((number, rule, where) for rule in self.rules.matches(line))
                    line_matches.extend((0, str(rule), {'part': self.rules.safe_label(str(part)), 'object': oid})
                                        for part, rule in inspection['extraRules'])
                    skips = [{'reason': str(item['code']), 'part': self.rules.safe_label(str(item['part'])),
                              'raw': str(item['part']), 'detail': str(item['detail']),
                              'digest': str(item.get('digest', ''))} for item in inspection['skips']]
                else:
                    skips = [{'reason': reason, 'part': '', 'raw': '', 'detail': '', 'digest': ''}]
                # Подтверждение применимо, только если машинная проверка этой версии
                # завершилась без блокирующих находок и без других пропусков.
                machine_clean = inspection is not None and not AuditRules.blocking(
                    [rule for _, rule, _ in line_matches]) and all(item['reason'] == 'visual-review' for item in skips)
                for revision in visible[oid]:
                    path = self.rules.safe_label(revision.path)
                    position = {'path': path, 'commit': revision.commit}
                    if contact_lines and Path(revision.path).name == 'pyproject.toml':
                        findings.extend({**position, 'line': number, 'rule': 'pyproject-contact'}
                                        for number in contact_lines)
                    path_rules = self.rules.matches(revision.path)
                    findings.extend({**position, 'line': 0, 'rule': rule} for rule in path_rules)
                    approvable = machine_clean and not AuditRules.blocking(path_rules) and path == revision.path
                    for skip in skips:
                        entry: dict[str, object] = {**position, 'reason': skip['reason'], 'object': oid,
                                                    'reasonText': SKIP_REASONS.get(skip['reason'], skip['reason'])}
                        if kind:
                            entry.update(kind=kind, part=skip['part'], detail=skip['detail'])
                        if skip['reason'] == 'visual-review' and inspection is not None:
                            visual = approvable and skip['part'] == skip['raw'] and bool(skip['digest'])
                            entry.update(sha256=str(inspection['sha256']), partSha256=skip['digest'], approvable=visual)
                            key = (revision.path, str(inspection['sha256']), skip['raw'], skip['digest'])
                            if visual and key in self.approvals:
                                entry['approved'] = True
                                approved.append(entry)
                                continue
                        skipped.append(entry)
                        located.append((entry, revision.path, oid))
                    findings.extend({**position, 'line': number, 'rule': rule, **where}
                                    for number, rule, where in line_matches)
        if located:
            # Чтобы оператор не исключил ресурс, нужный сборке: есть ли эта
            # версия на выдаваемой ветке и какие текстовые файлы веток на неё ссылаются.
            tip_paths, tip_texts = self.git.tip_files()
            for entry, raw_path, oid in located:
                entry['atTip'] = tip_paths.get(raw_path) == oid
                entry['referencedBy'] = [self.rules.safe_label(item) for item in self.references(raw_path, tip_texts)]
        heads = {}
        for index, (name, oid) in enumerate(self.git.heads().items(), 1):
            shown = self.rules.safe_label(name)
            heads[f'{shown} ({index})' if shown == '[скрыто]' else shown] = oid
        return {
            'heads': heads,
            'authors': [self.rules.safe_label(author) for author in self.git.authors()],
            'commits': commits,
            'findings': findings,
            'skipped': skipped,
            'approved': approved,
            'ignored': sum(len(paths) - len(visible[oid]) for oid, paths in versions.items()),
        }


class HostAuditCommand:
    def __init__(self, public: Path, settings: Path, rules: Path, report: Path) -> None:
        self.public = public
        self.settings = settings
        self.rules = rules
        self.report = report

    def input(self, candidate: Path | None) -> tuple[str, Path, AuditRules]:
        generation = candidate.parent.name if candidate else (self.public / 'current').read_text().strip()
        if not re.fullmatch(r'view-[a-zA-Z0-9]{10}', generation):
            raise ValueError('Не найдена опубликованная версия зеркала.')
        self.rules.parent.mkdir(parents=True, exist_ok=True)
        if not self.rules.exists():
            with self.rules.open('x', encoding='utf8') as output:
                json.dump({'domains': [], 'markers': [], 'ignored_paths': []}, output, indent=2)
                output.write('\n')
        saved = json.loads(self.rules.read_text())
        settings = json.loads(self.settings.read_text())
        self.aggregate_only = settings.get('projectionGate') is True
        rules = AuditRules.load(saved, settings)
        if candidate is not None:
            rules = rules.strict()
        return generation, candidate or (self.public / generation / 'clean.git'), rules

    def write(self, generation: str, result: dict[str, object]) -> None:
        if self.aggregate_only:
            # Не выводить пути, части файлов, имена авторов или веток даже
            # при ручном аудите после смены правил или подмены ревизии.
            result = {
                'commits': result['commits'], 'branches': len(result['heads']),
                'authors': len(result['authors']), 'ignored': result['ignored'],
                'findings': dict(Counter(item['rule'] for item in result['findings'])),
                'skipped': [{'reason': item['reason']} for item in result['skipped']],
            }
        result['generation'] = generation
        with tempfile.NamedTemporaryFile(
            mode='w', encoding='utf8', dir=self.report.parent, delete=False,
        ) as draft:
            json.dump(result, draft, ensure_ascii=False, indent=2)
            draft.write('\n')
        os.replace(draft.name, self.report)
        if self.aggregate_only:
            print(f"Проекция Git. Коммитов {result['commits']}, пропущено версий {len(result['skipped'])}.")
            return
        keys = Counter((row['path'], row['rule']) for row in result['findings'])
        print('Ветки:', ', '.join(result['heads']))
        print(f"Авторов в доступной истории: {len(result['authors'])}.")
        print(f"Проверено коммитов: {result['commits']}. Находок: {len(result['findings'])}. "
              f"Пропущено версий файлов: {len(result['skipped'])}. Исключено правилами: {result['ignored']}.")
        if result.get('approved'):
            print(f"Подтверждено после визуальной проверки: {len(result['approved'])}.")
        reasons = Counter(row['reason'] for row in result['skipped'])
        if reasons:
            print('Причины пропуска:', ', '.join(f'{reason} {count}' for reason, count in reasons.most_common()))
        for (path, rule), count in keys.most_common(12):
            print(f'{path}  {rule}  {count}')
        print(f'Полный отчёт: {self.report}')
        print(f'Правила: {self.rules}')


# Прежние имена модуля: совместимость импортов (тесты, стенды, документированная
# команда проверки objects.inv на хосте).
readable = BlobContent.readable
sphinx_inventory = BlobContent.sphinx_inventory
header_valid = BlobContent.header_valid
inventory_text = BlobContent.inventory_text
load_inspector = InspectorPool.load_module
inspect_isolated = InspectorPool.inspect_once
references = MirrorAudit.references


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description='Проверить опубликованное Git-зеркало.')
    for argument in ('public', 'settings', 'rules', 'report'):
        parser.add_argument(argument, type=Path)
    parser.add_argument('--candidate', type=Path)
    parser.add_argument('--approvals', type=Path, help='подтверждения визуальной проверки проекта')
    parser.add_argument('--store', default='', help='идентификатор хранилища проекта для подтверждений')
    arguments = parser.parse_args()
    try:
        approvals = VisualApprovals.load(arguments.approvals, arguments.store) if arguments.approvals else frozenset()
    except (OSError, ValueError):
        parser.exit(1, 'Подтверждения визуальной проверки повреждены или относятся к другому проекту. '
                       'Публикация отклонена.\n')
    try:
        command = HostAuditCommand(arguments.public, arguments.settings, arguments.rules, arguments.report)
        generation, mirror, rules = command.input(arguments.candidate)
        env = {key: value for key, value in os.environ.items() if not key.startswith('GIT_')}
        env.update(GIT_CONFIG_NOSYSTEM='1', GIT_CONFIG_GLOBAL=os.devnull, GIT_NO_LAZY_FETCH='1')
        result = MirrorAudit(GitAuditRepository(mirror, env), rules, approvals).run()
        command.write(generation, result)
        if arguments.candidate and (result['skipped'] or AuditRules.blocking(
            [item['rule'] for item in result['findings']]
        )):
            parser.exit(2, 'В копии остались запрещённые данные или непроверенные файлы. Публикация отклонена.\n')
    except (OSError, ValueError, subprocess.SubprocessError):
        parser.exit(1, 'Не удалось проверить зеркало. Проверьте состояние публикации и формат правил.\n')
