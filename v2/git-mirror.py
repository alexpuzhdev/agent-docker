import base64
import fcntl
import fnmatch
import hashlib
import hmac
import io
import json
import os
import re
import resource
import shlex
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import time
from collections.abc import Generator
from contextlib import closing, contextmanager
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path
from typing import Protocol, TypedDict

ROOT = Path(os.environ.get('GIT_MIRROR_ROOT', '/mirror')).resolve()
CONFIG = Path(os.environ.get('GIT_MIRROR_CONFIG', '/config/git/repository.json'))
UPSTREAM = Path(os.environ.get('GIT_MIRROR_UPSTREAM', '/config/upstream'))
REMOTE = os.environ.get('GIT_MIRROR_REMOTE', '')
HOST_DIRECT = os.environ.get('GIT_HOST_DIRECT') == '1'
if HOST_DIRECT:
    # Только на хосте: в образ шлюза копируются файлы верхнего уровня v2/
    # (Dockerfile), каталога host/ там нет, а аудит публикации выполняет хост.
    from host.git_audit import AuditRules, GitAuditRepository, MirrorAudit, VisualApprovals
MIRRORS = ROOT / 'mirrors'
LEGACY = (ROOT / 'clean.git', ROOT / 'source.git', ROOT / 'state.json')
CLEAN = SOURCE = STATE = None
PROVIDERS = {
    'github': {'field': 'repository', 'suffixes': ('.git',), 'username': 'x-access-token',
               'token': r'[a-zA-Z0-9_-]{10,512}',
               'repository': r'[a-zA-Z0-9][a-zA-Z0-9-]{0,38}/[a-zA-Z0-9][a-zA-Z0-9_.-]{0,99}'},
    'gitlab': {'field': 'project', 'suffixes': ('.git', '.atom'), 'username': 'oauth2',
               'token': r'[a-zA-Z0-9_.-]{10,512}',
               'repository': r'[a-zA-Z0-9_][a-zA-Z0-9_.-]{0,254}(?:/[a-zA-Z0-9_][a-zA-Z0-9_.-]{0,254}){1,19}'},
}
GITHUB = 'https://github.com'
ORIGIN_PATTERN = (r'https://(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)*[a-z](?:[a-z0-9-]{0,61}[a-z0-9])?'
                  r'(?::(?:[1-9][0-9]{0,3}|[1-5][0-9]{4}|6[0-4][0-9]{3}|65[0-4][0-9]{2}|655[0-2][0-9]|6553[0-5]))?(?:/[a-zA-Z0-9_~-][a-zA-Z0-9_.~-]*)*')
READ_BRANCH = 'main'
WORK_BRANCH = 'work'
LAYOUT = 3
IDENTITY = {
    'GIT_AUTHOR_NAME': 'agent-docker', 'GIT_AUTHOR_EMAIL': 'agent-docker@localhost',
    'GIT_COMMITTER_NAME': 'agent-docker', 'GIT_COMMITTER_EMAIL': 'agent-docker@localhost',
}
SNAPSHOT_DATE = '946684800 +0000'
EXCLUDED_ROOTS = {'.github', '.gitlab'}
EXCLUDED_FILES = {'.gitmodules', '.gitlab-ci.yml', '.mailmap', '.git-blame-ignore-revs'}
MAX_COMMITS = 100
MAX_PUSH_SIZE = '256m'
GITLINK = b'160000'
ZERO = '0' * 40
READ_ALIAS = re.compile(r'[a-z][a-z0-9-]{0,31}')
MAX_FILTERED_BLOB = 2 * 1024 * 1024
PROJECTION_FILE = 'projection.sqlite3'
# Имя ветки upstream: части через /, каждая с буквы или цифры; точка допустима
# внутри части (release/1.0), но не «..», не в конце части и не суффикс .lock —
# подмножество правил git check-ref-format без символов оболочки и JSON.
UPSTREAM_BRANCH = re.compile(r'(?!.*\.\.)(?!.*\.lock(?:/|$))'
                             r'(?:[a-zA-Z0-9](?:[a-zA-Z0-9_.-]*[a-zA-Z0-9_-])?/)*'
                             r'[a-zA-Z0-9](?:[a-zA-Z0-9_.-]*[a-zA-Z0-9_-])?')


class Refused(Exception):
    EXIT_CODE = 1


class WorkOnly(Refused):
    EXIT_CODE = 7


class BranchDenied(Refused):
    EXIT_CODE = 8


class MissingBranch(Refused):
    """Явно указанная базовая ветка или ветка чтения отсутствует в upstream.

    Синхронизация останавливается без возврата к ветке по умолчанию: гостю
    остаётся последняя проверенная копия только для чтения."""

    EXIT_CODE = 6


class UpstreamDenied(Refused):
    """Подтверждённый отказ провайдера в чтении: токен отозван или репозиторий закрыт.

    Отличается от временной недоступности тем, что последнюю копию больше
    нельзя выдавать гостю. Хост узнаёт об этом по отдельному коду выхода.
    """

    EXIT_CODE = 3


class UpstreamUnavailable(Refused):
    """Временный сбой upstream: сеть, ответ 5xx, разовый отказ или TLS.

    Последняя проверенная копия остаётся у гостя только для чтения. Ошибка
    проверки сертификата получает свой код выхода: её нужно показать
    оператору отдельно, но выдачу она, как и любой временный сбой, не снимает.
    """

    TLS_EXIT_CODE = 4

    def __init__(self, message: str, tls: bool = False) -> None:
        super().__init__(message)
        self.tls = tls


class Upstream:
    """Сетевые вызовы git к upstream и разбор их отказов.

    Отказ в доступе считается подтверждённым, только если провайдер ответил
    401, 403 или 404 и повторная проверка чтения сразу после этого тоже
    отказала. Отказ при записи (защищённая ветка, права токена) отзывом не
    считается, пока чтение работает. Текст ошибок git разбирается в локали C:
    clean_env её задаёт, иначе переведённые сообщения выглядели бы как сбой сети.
    """

    DENIED = (
        'returned error: 401', 'returned error: 403', 'returned error: 404',
        'authentication failed', 'could not read username', 'repository not found',
        'access denied', 'not authorized',
    )
    DENIED_PATTERN = re.compile(r"repository '[^']*' not found")
    TLS = (
        'ssl certificate problem', 'server certificate verification failed', 'certificate verify failed',
        'unable to get local issuer certificate', 'self-signed certificate', 'self signed certificate',
        'ssl: no alternative certificate subject name', 'certificate has expired', 'ssl_connect',
        # Сборки git с libcurl-gnutls (Debian) пишут иначе, чем с OpenSSL.
        'server verification failed', 'certificate signer not trusted', 'certificate is not trusted',
        'ssl peer certificate', 'gnutls_handshake',
    )
    CONFIRM_DELAY = float(os.environ.get('GIT_HOST_DENIAL_CONFIRM_DELAY', '1'))

    @staticmethod
    def push(url: str, env: dict[str, str], branch: str, current: str | None, tip: str) -> None:
        lease = f'--force-with-lease=refs/heads/{branch}:{current or ""}'
        if Upstream.run(SOURCE, 'push', '-q', url, f'{tip}:refs/heads/{branch}', lease, url=url, env=env,
                        writing=True).returncode:
            raise Refused('Репозиторий не принял изменения. Выполните git pull --rebase и повторите push.')

    @classmethod
    def denied(cls, stderr: bytes) -> bool:
        text = stderr.decode('utf8', errors='replace').casefold()
        return any(marker in text for marker in cls.DENIED) or bool(cls.DENIED_PATTERN.search(text))

    @classmethod
    def tls_failure(cls, stderr: bytes) -> bool:
        text = stderr.decode('utf8', errors='replace').casefold()
        return any(marker in text for marker in cls.TLS)

    @classmethod
    def read_denied(cls, url: str, env: dict[str, str]) -> bool:
        time.sleep(cls.CONFIRM_DELAY)
        probe = git(ROOT, 'ls-remote', url, 'HEAD', env=env, check=False)
        return probe.returncode != 0 and cls.denied(probe.stderr)

    @staticmethod
    def limit_listing() -> None:
        resource.setrlimit(resource.RLIMIT_FSIZE, (1024 * 1024,) * 2)

    @staticmethod
    def list_patterns(repo: Path, args: tuple[str, ...], env: dict[str, str]) -> subprocess.CompletedProcess[bytes]:
        with tempfile.TemporaryFile(dir=ROOT / 'tmp') as listing:
            result = subprocess.run(['git', '-C', str(repo), *args], env=env, stdout=listing,
                                    stderr=subprocess.PIPE, timeout=600, preexec_fn=Upstream.limit_listing)
            listing.seek(0)
            result.stdout = listing.read()
            return result

    @classmethod
    def run(cls, repo, *args, url: str, env: dict[str, str], writing: bool = False) -> subprocess.CompletedProcess:
        """Вызов git с адресом upstream. Отказ переводится в понятное исключение."""
        try:
            if args[0] == 'ls-remote' and any('*' in arg for arg in args):
                result = cls.list_patterns(repo, args, env)
            else:
                result = git(repo, *args, env=env, check=False)
        except subprocess.TimeoutExpired:
            # Тайм-аут — временный сбой с общим текстом, как любая сетевая ошибка.
            raise subprocess.CalledProcessError(1, 'git') from None
        if result.returncode == 0:
            return result
        if cls.tls_failure(result.stderr):
            raise UpstreamUnavailable('Сертификат upstream не прошёл проверку.', tls=True)
        if cls.denied(result.stderr):
            if cls.read_denied(url, env):
                raise UpstreamDenied('Репозиторий отказал в доступе.')
            if writing:
                raise Refused('Провайдер не принял запись: проверьте права токена и защиту ветки.')
            raise UpstreamUnavailable('Провайдер временно отказал в доступе.')
        return result


@dataclass(frozen=True)
class BranchRules:
    read: tuple[str, ...]
    write: tuple[str, ...]

    @staticmethod
    def matches(pattern: str, branch: str) -> bool:
        return branch.startswith(pattern[:-1]) if pattern.endswith('/*') else branch == pattern

    @classmethod
    def overlap(cls, first: str, second: str) -> bool:
        return cls.matches(first, second) or cls.matches(second, first)

    @staticmethod
    def valid(branch: str) -> bool:
        return len(branch) <= 120 and branch != 'HEAD' and bool(UPSTREAM_BRANCH.fullmatch(branch))

    @classmethod
    def parse(cls, rules: object, base: str | None, write: bool) -> 'BranchRules':
        if not base or not cls.valid(base) or not isinstance(rules, dict) or set(rules) - {'read', 'write'}:
            raise ValueError('Укажите базовую ветку и правила read и write.')
        read, writes = rules.get('read', []), rules.get('write', [])
        if not isinstance(read, list) or not isinstance(writes, list) or bool(writes) != write:
            raise ValueError('Запись и список разрешённых веток должны соответствовать друг другу.')
        return cls.checked(read, writes, base)

    @classmethod
    def checked(cls, read: list[str], writes: list[str], base: str) -> 'BranchRules':
        patterns = read + writes
        if len(patterns) > 64 or any(not isinstance(item, str) or len(item) > 120 or
                                    not cls.valid(item.removesuffix('/*')) for item in patterns):
            raise ValueError('Разрешены до 64 имён веток или масок вида feat/*.')
        if any(cls.overlap(a, b) for a in writes for b in [base, 'main', 'master', *read]):
            raise ValueError('Запись пересекается с защищённой веткой или правилом чтения.')
        return cls(tuple(read), tuple(writes))

    def allows(self, branch: str, *, writing: bool) -> bool:
        patterns = self.write if writing else self.read + self.write
        return self.valid(branch) and any(self.matches(pattern, branch) for pattern in patterns)


class MirrorConfig(TypedDict):
    provider: str
    origin: str
    repository: str
    token: str
    branch: str | None
    readBranches: dict[str, str]
    baseBranch: str | None
    rules: BranchRules | None


class BranchTip(TypedDict):
    upstream: str | None
    base: str
    clean: str


class MirrorState(TypedDict, total=False):
    key: dict[str, object]
    branches: dict[str, BranchTip]
    projectionPush: list[tuple[str, str]]


class ProjectionStore:
    """Соответствия объектов исходного репозитория и очищенной копии."""

    def __init__(self, database: sqlite3.Connection) -> None:
        self.database = database
        database.execute('CREATE TABLE IF NOT EXISTS projection (source TEXT PRIMARY KEY, clean TEXT NOT NULL)')
        database.execute('CREATE TABLE IF NOT EXISTS trees (source TEXT PRIMARY KEY, clean TEXT NOT NULL)')

    def known_commit(self, source: str) -> str | None:
        row = self.database.execute('SELECT clean FROM projection WHERE source = ?', (source,)).fetchone()
        return row[0] if row else None

    def originals(self, clean: set[str]) -> dict[str, str]:
        self.database.execute('CREATE INDEX IF NOT EXISTS projected_commit ON projection(clean)')
        slots = ','.join('?' for _ in clean)
        rows = self.database.execute(f'SELECT clean, source FROM projection WHERE clean IN ({slots})', tuple(clean))
        return dict(rows)

    def save_batch(self, changes: dict[str, str]) -> None:
        if not changes:
            return
        slots = ','.join('?' for _ in changes)
        rows = self.database.execute(f'SELECT source, clean FROM projection WHERE source IN ({slots})', tuple(changes))
        if any(changes[raw] != clean for raw, clean in rows):
            raise Refused('Коммит уже опубликован с другими метаданными.')
        self.remember_commits(list(changes.items()))

    @classmethod
    @contextmanager
    def open(cls) -> Generator['ProjectionStore', None, None]:
        with closing(sqlite3.connect(STATE.parent / PROJECTION_FILE)) as database, database:
            yield cls(database)

    def known_tree(self, source: str) -> str | None:
        row = self.database.execute('SELECT clean FROM trees WHERE source = ?', (source,)).fetchone()
        return row[0] if row else None

    def remember_tree(self, source: str, clean: str) -> None:
        self.database.execute('INSERT INTO trees VALUES (?, ?)', (source, clean))

    def remember_commits(self, commits: list[tuple[str, str]]) -> None:
        self.database.executemany('INSERT OR REPLACE INTO projection VALUES (?, ?)', commits)


class CommitGraph(Protocol):
    @staticmethod
    def upstream_refs(url: str, env: dict[str, str], patterns: list[str]) -> dict[str, str]:
        ...

    def read(self, tips: list[str], known: list[str]) -> Generator[tuple[str, str, list[str]], None, None]:
        ...


class GitCommitGraph(CommitGraph):
    @staticmethod
    def upstream_refs(url: str, env: dict[str, str], patterns: list[str]) -> dict[str, str]:
        listing = {}
        result = Upstream.run(SOURCE, 'ls-remote', url, *patterns, url=url, env=env)
        if result.returncode:
            raise subprocess.CalledProcessError(1, 'git')
        wildcard = any('*' in pattern for pattern in patterns)
        for line in io.BytesIO(result.stdout):
            sha, name = line.decode().rstrip('\n').split('\t', 1)
            listing[name] = sha
            if len(listing) > 256 and wildcard:
                raise Refused('Выбрано больше 256 веток. Сузьте правила чтения и записи.')
        return listing

    def read(self, tips: list[str], known: list[str]) -> Generator[tuple[str, str, list[str]], None, None]:
        args = ['git', '-C', str(SOURCE), 'log', '--topo-order', '--reverse', '--format=%H %T %P',
                *tips, '--not', *known]
        with subprocess.Popen(args, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                              text=True, env=clean_env()) as graph:
            try:
                assert graph.stdout is not None
                for line in graph.stdout:
                    commit, tree, *parents = line.split()
                    yield commit, tree, parents
            except BaseException:
                graph.kill()
                raise
            if graph.wait() != 0:
                raise RuntimeError('Не удалось получить историю разрешённых веток.')


@dataclass(frozen=True)
class ContentPolicy:
    excluded_paths: tuple[str, ...]
    replacements: tuple[tuple[bytes, bytes], ...]
    digest: str

    @classmethod
    def load(cls, path: Path) -> 'ContentPolicy':
        raw = path.read_bytes()
        rules = json.loads(raw)
        if not isinstance(rules, dict) or set(rules) - {'exclude', 'replace'}:
            raise ValueError('Некорректные правила фильтрации.')
        excluded_paths = rules.get('exclude', [])
        replacements = rules.get('replace', [])
        if not isinstance(excluded_paths, list) or any(
            not isinstance(pattern, str) or not pattern or len(pattern) > 1024 for pattern in excluded_paths
        ):
            raise ValueError('Поле exclude должно быть списком непустых шаблонов.')
        if not isinstance(replacements, list):
            raise ValueError('Поле replace должно быть списком замен.')
        pairs: list[tuple[bytes, bytes]] = []
        for rule in replacements:
            if not isinstance(rule, dict) or set(rule) != {'from', 'to'}:
                raise ValueError('Для каждой замены требуются from и to.')
            before, after = rule['from'], rule['to']
            if not isinstance(before, str) or not before or not isinstance(after, str):
                raise ValueError('Укажите непустую строку from и строку to.')
            pairs.append((before.encode(), after.encode()))
        return cls(tuple(excluded_paths), tuple(pairs), hashlib.sha256(raw).hexdigest())

    def excludes(self, path: str) -> bool:
        return any(fnmatch.fnmatchcase(path, pattern) for pattern in self.excluded_paths)

    def redact(self, data: bytes) -> bytes:
        result = data
        for before, after in self.replacements:
            growth = len(after) - len(before)
            if growth > 0 and len(result) + result.count(before) * growth > MAX_FILTERED_BLOB:
                raise Refused('Замена превышает предел размера файла.')
            result = result.replace(before, after)
        return result


class ContentFilter:
    def __init__(self, policy: ContentPolicy) -> None:
        self.policy = policy

    @lru_cache(maxsize=4096)
    def blob(self, oid: str) -> str:
        if not self.policy.replacements or int(output(SOURCE, 'cat-file', '-s', oid)) > MAX_FILTERED_BLOB:
            return oid
        original = git(SOURCE, 'cat-file', 'blob', oid).stdout
        if b'\0' in original:
            return oid
        filtered = self.policy.redact(original)
        if filtered == original:
            return oid
        return output(SOURCE, 'hash-object', '-w', '--stdin', input=filtered)


class HistoryProjection:
    """Общая очищенная история разрешённых веток."""

    @staticmethod
    def configured_branches(value: object) -> dict[str, str]:
        if not isinstance(value, dict):
            raise ValueError('Некорректная конфигурация веток чтения.')
        for alias, branch in value.items():
            if (not isinstance(alias, str) or not READ_ALIAS.fullmatch(alias) or alias in (READ_BRANCH, WORK_BRANCH)
                    or not isinstance(branch, str) or len(branch) > 120 or not UPSTREAM_BRANCH.fullmatch(branch)):
                raise ValueError('Некорректная конфигурация веток чтения.')
        return value

    def __init__(self, config: MirrorConfig, state: MirrorState, store: ProjectionStore,
                 graph: CommitGraph, content_filter: ContentFilter | None = None) -> None:
        self.content_filter = content_filter
        self.config = config
        self.state = state
        self.store = store
        self.graph = graph
        self.salt = hmac.digest(secret(), str(STATE.parent.name).encode(), 'sha256')
        self.identity = clean_env(**IDENTITY, GIT_AUTHOR_DATE=SNAPSHOT_DATE, GIT_COMMITTER_DATE=SNAPSHOT_DATE)

    def remote_tips(self) -> tuple[dict[str, str], str | None]:
        refs = {alias: f'refs/heads/{branch}' for alias, branch in self.config['readBranches'].items()}
        refs[READ_BRANCH] = MirrorSettings.base_ref(self.config)
        write_branch = self.config['branch']
        write_ref = f'refs/heads/{write_branch}' if write_branch else None
        url, env = remote_env(self.config)
        requested = list(refs.values()) + ([write_ref] if write_ref else [])
        rules = self.config.get('rules')
        if rules:
            requested.extend('refs/heads/' + pattern for pattern in rules.read + rules.write)
        remote = self.graph.upstream_refs(url, env, requested)
        if rules:
            base = self.config['baseBranch']
            refs = {name[11:]: name for name in remote if name.startswith('refs/heads/') and
                    (name[11:] == base or rules.allows(name[11:], writing=False))}
            if len(refs) > 256:
                raise Refused('Выбрано больше 256 веток. Сузьте правила чтения и записи.')
        if MirrorSettings.base_ref(self.config) not in remote:
            raise MissingBranch(MirrorSettings.base_missing(self.config))
        if rules:
            self.prune(set(refs))
        if not all(name in remote for name in refs.values()):
            raise MissingBranch('Одна из разрешённых веток чтения недоступна.')
        if write_ref and write_ref in remote:
            refs[WORK_BRANCH] = write_ref
        changed = {alias: name for alias, name in refs.items()
                   if ref(SOURCE, f'refs/source/{alias}') != remote[name]}
        if changed:
            refspecs = [f'+{name}:refs/source/{alias}' for alias, name in changed.items()]
            if Upstream.run(SOURCE, 'fetch', '-q', '--atomic', '--no-tags', url, *refspecs,
                            url=url, env=env).returncode:
                raise subprocess.CalledProcessError(1, 'git')
        tips = {alias: remote[name] for alias, name in refs.items()}
        if not all(ref(SOURCE, f'refs/source/{alias}') == value for alias, value in tips.items()):
            raise Refused('Ветка изменилась при обновлении. Повторите git fetch.')
        return tips, tips.get(WORK_BRANCH)

    def prune(self, desired: set[str]) -> None:
        for repo, prefix in ((CLEAN, 'heads'), (SOURCE, 'export'), (SOURCE, 'source')):
            names = output(repo, 'for-each-ref', '--format=%(refname:strip=2)', f'refs/{prefix}/')
            for name in set(names.splitlines()) - desired:
                git(repo, 'update-ref', '-d', f'refs/{prefix}/{name}')
        for name in self.state['branches'].keys() - desired:
            del self.state['branches'][name]

    def finish_push(self) -> None:
        pending = self.state.pop('projectionPush', [])
        if not pending:
            return
        expected = pending[-1][1]
        if settled_tip(WORK_BRANCH, expected) == expected:
            git(SOURCE, 'fetch', '-q', '--no-tags', str(CLEAN), '+refs/heads/work:refs/clean/work')
            self.store.remember_commits(pending)

    def populate(self, tips: dict[str, str]) -> None:
        if all(self.store.known_commit(tip) for tip in tips.values()):
            return
        previous = {entry['upstream'] for entry in self.state['branches'].values() if entry['upstream']}
        protected = sorted(value for value in previous if self.store.known_commit(value) and ref(SOURCE, value))
        commits: dict[str, str] = {}
        with closing(self.graph.read(sorted(set(tips.values())), protected)) as graph:
            for raw, tree, parents in graph:
                if raw in commits or self.store.known_commit(raw):
                    continue
                clean_tree = self.store.known_tree(tree)
                if clean_tree is None:
                    clean_tree = sanitized_tree(raw, self.content_filter)
                    self.store.remember_tree(tree, clean_tree)
                translated = [commits.get(parent) or self.store.known_commit(parent) for parent in parents]
                if any(parent is None for parent in translated):
                    raise RuntimeError('История разрешённых веток обновилась не полностью.')
                arguments = [value for parent in translated if parent is not None for value in ('-p', parent)]
                label = hmac.digest(self.salt, raw.encode(), 'sha256').hex()[:20]
                commits[raw] = output(SOURCE, 'commit-tree', clean_tree, *arguments, '-m',
                                      f'Изменение {label}', env=self.identity)
                if len(commits) >= 1024:
                    self.store.remember_commits(list(commits.items()))
                    commits.clear()
        self.store.remember_commits(list(commits.items()))

    def sync(self) -> None:
        tips, write = self.remote_tips()
        self.finish_push()
        self.populate(tips)
        if self.config['branch'] and not write:
            tips[WORK_BRANCH] = tips[READ_BRANCH]
        branches = self.state['branches']
        changed = {}
        for alias, upstream in tips.items():
            clean = self.store.known_commit(upstream)
            if not clean:
                raise RuntimeError('Не удалось построить историю разрешённой ветки.')
            tip = ref(CLEAN, f'refs/heads/{alias}')
            if clean != tip:
                changed[alias] = clean
            origin = write if alias == WORK_BRANCH and not self.config.get('rules') else upstream
            branches[alias] = {'upstream': origin, 'base': upstream, 'clean': clean}
        if changed:
            updates = [f'update refs/export/{alias} {clean}\n' for alias, clean in changed.items()]
            git(SOURCE, 'update-ref', '--stdin', input=''.join(updates).encode())
            refspecs = [f'+refs/export/{alias}:refs/heads/{alias}' for alias in changed]
            git(CLEAN, 'fetch', '-q', '--atomic', '--no-tags', str(SOURCE), *refspecs)
        if self.config.get('rules'):
            git(CLEAN, 'symbolic-ref', 'HEAD', f"refs/heads/{self.config['baseBranch']}")


def excluded(path):
    parts = path.split('/')
    return parts[0] in EXCLUDED_ROOTS or path in EXCLUDED_FILES or parts[-1] == 'CODEOWNERS'


# Переменные, которые меняют доверие TLS у curl и OpenSSL в обход настроек git.
TLS_OVERRIDES = ('SSL_CERT_FILE', 'SSL_CERT_DIR', 'CURL_CA_BUNDLE', 'REQUESTS_CA_BUNDLE')


def clean_env(**extra):
    env = {key: value for key, value in os.environ.items()
           if not key.startswith('GIT_') and key not in TLS_OVERRIDES and key != 'LANGUAGE'}
    # Отказы upstream разбираются по тексту git: он должен быть в локали C.
    env.update(GIT_CONFIG_NOSYSTEM='1', GIT_CONFIG_GLOBAL=os.devnull, GIT_TERMINAL_PROMPT='0',
               HOME=str(ROOT), TMPDIR=str(ROOT / 'tmp'), LC_ALL='C', **extra)
    return env


def git(repo, *args, env=None, input=None, check=True):
    result = subprocess.run(['git', '-C', str(repo), *args], env=env or clean_env(), input=input,
                            capture_output=True, timeout=600)
    if check and result.returncode:
        raise subprocess.CalledProcessError(result.returncode, args[0])
    return result


def output(repo, *args, **options):
    return git(repo, *args, **options).stdout.decode().strip()


def github_host(origin):
    host = origin.removeprefix('https://').split('/', 1)[0].split(':', 1)[0]
    return host == 'github.com' or host.endswith('.github.com')


def load_config() -> MirrorConfig:
    settings = json.loads(CONFIG.read_text())
    if isinstance(settings, dict) and 'projectionGate' in settings and (
            not HOST_DIRECT or not os.environ.get('GIT_HOST_STORE')):
        raise Refused('Проверяемая проекция доступна только в каталоге хоста.')
    return MirrorSettings.parse_config(settings)


class MirrorSettings:
    """Настройка зеркала: строгий разбор repository.json и базовая ветка проекта (main гостя)."""

    @staticmethod
    def parse_config(config: object) -> MirrorConfig:
        if not isinstance(config, dict):
            raise ValueError('Некорректная конфигурация Git-шлюза.')
        if 'projectionGate' in config and config['projectionGate'] is not True:
            raise ValueError('Некорректная настройка проверки проекции.')
        token, write = config.get('token'), config.get('write')
        provider = config.get('provider', 'github')
        origin = config.get('origin', GITHUB if provider == 'github' else None)
        rules = PROVIDERS.get(provider) if isinstance(provider, str) else None
        repository = config.get(rules['field']) if rules else None
        if (not rules or any(field in config for field in ('repository', 'project') if field != rules['field']) or
                not isinstance(repository, str) or repository.endswith(rules['suffixes']) or
                len(repository) > 1024 or not re.fullmatch(rules['repository'], repository) or
                not isinstance(token, str) or not re.fullmatch(rules['token'], token) or
                not isinstance(write, bool) or not isinstance(origin, str) or
                not re.fullmatch(ORIGIN_PATTERN, origin) or
                len(origin) > 512 or (provider == 'github') != (origin == GITHUB) or
                (provider != 'github' and github_host(origin))):
            raise ValueError('Некорректная конфигурация Git-шлюза.')
        reads = HistoryProjection.configured_branches(config.get('readBranches', {}))
        # Базовая ветка проекта: гость видит её как main, от неё строится новая
        # ветка записи. Без поля — ветка по умолчанию upstream (HEAD), как раньше.
        # Явное значение закреплено, даже если совпадает с текущей веткой по
        # умолчанию: смена default branch у владельца на него не влияет.
        base = config.get('baseBranch')
        if base is not None and (not isinstance(base, str) or not base or len(base) > 120 or
                                 not UPSTREAM_BRANCH.fullmatch(base)):
            raise ValueError('Некорректная базовая ветка.')
        branch = config.get('writeBranch')
        named = None
        if 'branchRules' in config:
            if branch or reads:
                raise ValueError('Нельзя совмещать алиасы веток и правила branchRules.')
            named = BranchRules.parse(config['branchRules'], base, write)
        writable = (write and isinstance(branch, str) and len(branch) <= 120 and branch not in ('main', 'master') and
                    UPSTREAM_BRANCH.fullmatch(branch) and branch != base and branch not in reads.values())
        return {'provider': provider, 'origin': origin, 'repository': repository, 'token': token,
                'branch': branch if writable else None, 'readBranches': reads, 'baseBranch': base, 'rules': named}

    @staticmethod
    def base_ref(config: MirrorConfig) -> str:
        """Ссылка upstream, которую гость видит как main."""
        return f'refs/heads/{config["baseBranch"]}' if config['baseBranch'] else 'HEAD'

    @staticmethod
    def base_missing(config: MirrorConfig) -> str:
        if config['baseBranch']:
            return 'Базовая ветка проекта не найдена в upstream. Новая копия не опубликована.'
        return 'В репозитории нет ветки по умолчанию.'


class HostLocate:
    """Команда host-locate: путь зеркала, которое выбрала бы синхронизация, без обращения к upstream."""

    @staticmethod
    def run() -> None:
        """Путь зеркала, которое выбрала бы синхронизация при текущей настройке и
        правилах фильтрации. Без обращения к upstream и без удаления других зеркал."""
        if not HOST_DIRECT:
            raise Refused('Поиск зеркала доступен только на хосте.')
        with locked():
            config = load_config()
            policy_path = os.environ.get('GIT_HOST_CONTENT_POLICY')
            policy = ContentPolicy.load(Path(policy_path)) if policy_path else None
            key, home = select(config, policy)
            if saved_state(key) is None:
                raise Refused('Зеркало для текущей настройки и правил не построено.')
            print(home.relative_to(ROOT))


# Прежние имена модуля: совместимость импортов (тесты, стенды, внешние вызовы).
parse_config = MirrorSettings.parse_config
base_ref = MirrorSettings.base_ref
base_missing = MirrorSettings.base_missing
host_locate = HostLocate.run


def remote_env(config):
    if REMOTE:
        return REMOTE, clean_env()
    username = PROVIDERS[config['provider']]['username']
    credentials = base64.b64encode(f'{username}:{config["token"]}'.encode()).decode()
    proxy = '' if HOST_DIRECT else UPSTREAM.read_text().strip()
    # TLS проверяется всегда. Доверенный CA проекта задаётся только на хосте и
    # заменяет системный набор: доверие к upstream не шире указанного CA.
    # Порог скорости обрывает зависшее соединение раньше общего тайм-аута.
    options = [('http.proxy', proxy), ('http.followRedirects', 'false'),
               ('http.extraHeader', f'Authorization: Basic {credentials}'), ('credential.helper', ''),
               ('http.sslVerify', 'true'), ('http.lowSpeedLimit', '1000'), ('http.lowSpeedTime', '60')]
    ca_file = os.environ.get('GIT_HOST_CA_FILE', '')
    if ca_file:
        if not HOST_DIRECT or not Path(ca_file).is_file():
            raise Refused('Доверенный CA задаётся только для зеркала хоста.')
        options.append(('http.sslCAInfo', ca_file))
    env = clean_env(GIT_CONFIG_COUNT=str(len(options)))
    if HOST_DIRECT:
        env = {key: value for key, value in env.items() if not key.lower().endswith('_proxy')}
    for index, (key, value) in enumerate(options):
        env[f'GIT_CONFIG_KEY_{index}'] = key
        env[f'GIT_CONFIG_VALUE_{index}'] = value
    return f'{config["origin"]}/{config["repository"]}.git', env


@contextmanager
def locked():
    ROOT.mkdir(parents=True, exist_ok=True)
    with open(ROOT / 'lock', 'a') as handle:
        fcntl.flock(handle, fcntl.LOCK_EX)
        yield


def secret():
    path = ROOT / 'secret'
    try:
        value = path.read_bytes()
    except FileNotFoundError:
        value = b''
    if len(value) == 32:
        return value
    value = os.urandom(32)
    descriptor, draft = tempfile.mkstemp(dir=ROOT, prefix='secret-')
    with os.fdopen(descriptor, 'wb') as handle:
        handle.write(value)
        handle.flush()
        os.fsync(handle.fileno())
    os.replace(draft, path)
    return value


def select(config, policy: ContentPolicy | None = None):
    global CLEAN, SOURCE, STATE
    key = {'layout': LAYOUT, 'repository': config['repository'], 'writeBranch': config['branch']}
    if policy is not None:
        key['contentPolicy'] = policy.digest
    if config['readBranches']:
        key['readBranches'] = config['readBranches']
    if config.get('rules'):
        key['namedBranches'] = True
    if config['provider'] != 'github':
        key.update(provider=config['provider'], origin=config['origin'])
    name = hmac.new(secret(), json.dumps(key, sort_keys=True).encode(), hashlib.sha256).hexdigest()
    home = MIRRORS / name
    CLEAN, SOURCE, STATE = home / 'clean.git', home / 'source.git', home / 'state.json'
    return key, home


def remove(path):
    if path.is_dir() and not path.is_symlink():
        shutil.rmtree(path)
    elif path.is_symlink() or path.exists():
        path.unlink()


def retire(home):
    scratch = ROOT / 'tmp'
    scratch.mkdir(parents=True, exist_ok=True)
    stale = [path for path in LEGACY if path.is_symlink() or path.exists()]
    stale += [path for path in ROOT.glob('tmp?*') if path.is_file()]
    if MIRRORS.is_dir():
        stale += [other for other in MIRRORS.iterdir() if other != home]
    for path in stale:
        try:
            os.rename(path, scratch / f'retired-{os.urandom(8).hex()}')
        except OSError:
            remove(path)
    for path in scratch.glob('retired-*'):
        if path.is_dir() and not path.is_symlink():
            shutil.rmtree(path, ignore_errors=True)
        else:
            path.unlink(missing_ok=True)


def saved_state(key):
    try:
        state = json.loads(STATE.read_text())
    except (OSError, ValueError):
        return None
    return state if isinstance(state, dict) and state.get('key') == key and CLEAN.is_dir() and SOURCE.is_dir() else None


def save_state(state):
    with tempfile.NamedTemporaryFile('w', dir=STATE.parent, delete=False) as draft:
        json.dump(state, draft)
    os.replace(draft.name, STATE)


def load_state(key):
    state = saved_state(key)
    if state is None:
        for path in (CLEAN, SOURCE, STATE, STATE.parent / PROJECTION_FILE,
                     STATE.parent / f'{PROJECTION_FILE}-journal'):
            remove(path)
        state = {'key': key, 'branches': {}}
    return state


def prepare(keep_history: bool) -> None:
    (ROOT / 'tmp').mkdir(parents=True, exist_ok=True)
    STATE.parent.mkdir(parents=True, exist_ok=True)
    if not SOURCE.exists():
        git(ROOT, 'init', '-q', '--bare', str(SOURCE))
        if keep_history:
            # База соответствий хранит ссылки и на коммиты до переписывания веток.
            git(SOURCE, 'config', 'gc.auto', '0')
    if not CLEAN.exists():
        git(ROOT, 'init', '-q', '--bare', f'--initial-branch={READ_BRANCH}', str(CLEAN))
        for key, value in (('http.receivepack', 'true'), ('receive.denyDeletes', 'true'),
                           ('receive.denyNonFastForwards', 'true'), ('receive.maxInputSize', MAX_PUSH_SIZE),
                           ('core.hooksPath', str(ROOT / 'hooks'))):
            git(CLEAN, 'config', key, value)
    hooks = ROOT / 'hooks'
    hooks.mkdir(exist_ok=True)
    hook = hooks / 'pre-receive'
    content = f'#!/bin/sh\nexec {shlex.quote(sys.executable)} {shlex.quote(str(Path(__file__).resolve()))} receive\n'
    if not hook.exists() or hook.read_text() != content:
        hook.write_text(content)
        hook.chmod(0o755)


def ref(repo, name, env=None):
    result = git(repo, 'rev-parse', '-q', '--verify', name + '^{commit}', env=env, check=False)
    return result.stdout.decode().strip() or None


def upstream_heads(config, branch):
    """Вершины базовой ветки (main гостя) и ветки записи в upstream."""
    url, env = remote_env(config)
    base = MirrorSettings.base_ref(config)
    patterns = [base] + ([f'refs/heads/{branch}'] if branch else [])
    listing = GitCommitGraph.upstream_refs(url, env, patterns)
    if base not in listing:
        raise MissingBranch(MirrorSettings.base_missing(config))
    return listing[base], listing.get(f'refs/heads/{branch}') if branch else None


def fetch(config, branch):
    head, write = upstream_heads(config, branch)
    if ref(SOURCE, 'refs/source/head') == head and (not write or ref(SOURCE, 'refs/source/write') == write):
        return head, write
    url, env = remote_env(config)
    refspecs = [f'+{MirrorSettings.base_ref(config)}:refs/source/head']
    if write:
        refspecs.append(f'+refs/heads/{branch}:refs/source/write')
    if Upstream.run(SOURCE, 'fetch', '-q', '--no-tags', '--depth=1', url, *refspecs, url=url, env=env).returncode:
        raise subprocess.CalledProcessError(1, 'git')
    head = ref(SOURCE, 'refs/source/head')
    write = ref(SOURCE, 'refs/source/write') if write else None
    return head, write


def sanitized_tree(commit, content_filter: ContentFilter | None = None):
    with tempfile.TemporaryDirectory(dir=ROOT / 'tmp') as scratch:
        env = clean_env(GIT_INDEX_FILE=f'{scratch}/index', GIT_WORK_TREE=scratch)
        git(SOURCE, 'read-tree', commit, env=env)
        drop = []
        replacements = []
        for entry in git(SOURCE, 'ls-files', '-s', '-z', env=env).stdout.split(b'\0'):
            if not entry:
                continue
            info, name = entry.split(b'\t', 1)
            path = name.decode('utf-8', 'surrogateescape')
            if info.startswith(GITLINK) or excluded(path) or (content_filter and content_filter.policy.excludes(path)):
                drop.append(name)
                continue
            if content_filter is not None:
                mode, oid, _ = info.split()
                clean = content_filter.blob(oid.decode()).encode()
                if clean != oid:
                    replacements.append(mode + b' ' + clean + b'\t' + name + b'\0')
        if drop:
            git(SOURCE, 'update-index', '--force-remove', '-z', '--stdin', env=env, input=b'\0'.join(drop) + b'\0')
        if replacements:
            git(SOURCE, 'update-index', '-z', '--index-info', env=env, input=b''.join(replacements))
        return output(SOURCE, 'write-tree', env=env)


def publish(name, tree, parent):
    if parent:
        git(SOURCE, 'fetch', '-q', '--no-tags', str(CLEAN), f'+refs/heads/{name}:refs/clean/{name}')
    env = clean_env(**IDENTITY, GIT_AUTHOR_DATE=SNAPSHOT_DATE, GIT_COMMITTER_DATE=SNAPSHOT_DATE)
    commit = output(SOURCE, 'commit-tree', tree, *(['-p', parent] if parent else []), '-m', 'Снимок репозитория', env=env)
    git(SOURCE, 'update-ref', f'refs/export/{name}', commit)
    git(CLEAN, 'fetch', '-q', '--no-tags', str(SOURCE), f'+refs/export/{name}:refs/heads/{name}')
    return commit


def settled_tip(name, expected):
    for _ in range(50):
        tip = ref(CLEAN, f'refs/heads/{name}')
        if tip == expected:
            break
        time.sleep(0.1)
    return tip


def sync_branch(state, name, upstream, base, content_filter: ContentFilter | None = None):
    entry = state['branches'].get(name)
    tip = settled_tip(name, entry['clean']) if entry else ref(CLEAN, f'refs/heads/{name}')
    if entry and entry['upstream'] == upstream and entry['base'] == base and entry['clean'] == tip:
        return
    tree = sanitized_tree(base, content_filter)
    pending = entry and entry['clean'] != tip and ref(CLEAN, entry['clean'])
    if (pending and (not tip or not git(CLEAN, 'merge-base', '--is-ancestor', tip, pending, check=False).returncode) and
            output(CLEAN, 'rev-parse', pending + '^{tree}') == tree):
        git(CLEAN, 'update-ref', f'refs/heads/{name}', pending)
        state['branches'][name] = {'upstream': upstream, 'base': base, 'clean': pending}
        return
    if tip and output(CLEAN, 'rev-parse', tip + '^{tree}') == tree:
        commit = tip
    else:
        commit = publish(name, tree, tip)
    state['branches'][name] = {'upstream': upstream, 'base': base, 'clean': commit}


def sync():
    with locked():
        config = load_config()
        policy_path = os.environ.get('GIT_HOST_CONTENT_POLICY')
        if policy_path and not HOST_DIRECT:
            raise Refused('Фильтр содержимого доступен только для зеркала хоста.')
        policy = ContentPolicy.load(Path(policy_path)) if policy_path else None
        content_filter = ContentFilter(policy) if policy else None
        key, home = select(config, policy)
        retire(home)
        state = load_state(key)
        keep_history = bool(config['readBranches'] or config['rules'])
        prepare(keep_history)
        if keep_history:
            with ProjectionStore.open() as store:
                HistoryProjection(config, state, store, GitCommitGraph(), content_filter).sync()
            save_state(state)
            print(home.relative_to(ROOT))
            return
        branch = config['branch']
        head, write = fetch(config, branch)
        sync_branch(state, READ_BRANCH, head, head, content_filter)
        if branch:
            entry = state['branches'].get(WORK_BRANCH)
            if write:
                sync_branch(state, WORK_BRANCH, write, write, content_filter)
            elif (not entry or entry['upstream'] is not None or entry['base'] != head or
                  settled_tip(WORK_BRANCH, entry['clean']) != entry['clean']):
                main = state['branches'][READ_BRANCH]['clean']
                git(CLEAN, 'update-ref', f'refs/heads/{WORK_BRANCH}', main)
                git(SOURCE, 'update-ref', 'refs/source/base', head)
                state['branches'][WORK_BRANCH] = {'upstream': None, 'base': head, 'clean': main}
        save_state(state)
        print(home.relative_to(ROOT))


def resolve():
    with locked():
        key, home = select(load_config())
        retire(home)
        if saved_state(key) is None:
            raise Refused('Зеркало текущего назначения ещё не готово.')
        print(home.relative_to(ROOT))


class CommitPatch:
    @staticmethod
    def protected(tip: str, content_filter: ContentFilter | None) -> set[bytes]:
        visible = sanitized_tree(tip, content_filter)
        return set(git(SOURCE, 'diff-tree', '--name-only', '-r', '--no-renames', '-z',
                       tip + '^{tree}', visible).stdout.split(b'\0'))

    @staticmethod
    def apply(tip: str, parent: str, commit: str, hook: dict[str, str], protected_paths: set[bytes],
              content_filter: ContentFilter | None) -> str:
        changes = git(CLEAN, 'diff-tree', '-r', '--no-renames', '-z', parent, commit, env=hook).stdout.split(b'\0')
        for info, name in zip(changes[0::2], changes[1::2]):
            modes = info.lstrip(b':').split(b' ')[:2]
            path = name.decode('utf8', errors='surrogateescape')
            filtered = name in protected_paths or (content_filter is not None and content_filter.policy.excludes(path))
            if GITLINK in modes or excluded(path):
                raise Refused('Изменение служебных файлов и подмодулей репозитория не разрешено.')
            if filtered:
                raise Refused('Изменение отфильтрованных файлов не разрешено.')
        patch = git(CLEAN, 'diff-tree', '-p', '--binary', '--full-index', '--no-renames', '--no-ext-diff',
                    '--no-textconv', parent, commit, env=hook).stdout
        with tempfile.TemporaryDirectory(dir=ROOT / 'tmp') as scratch:
            index = clean_env(GIT_INDEX_FILE=f'{scratch}/index', GIT_WORK_TREE=scratch)
            git(SOURCE, 'read-tree', tip, env=index)
            if patch and git(SOURCE, 'apply', '--cached', '--binary', env=index, input=patch, check=False).returncode:
                raise Refused('Изменения конфликтуют с веткой. Выполните git pull --rebase и повторите push.')
            return output(SOURCE, 'write-tree', env=index)


def export(config, state, old, new, *, incoming: dict[str, str] | None = None,
           content_filter: ContentFilter | None = None):
    branch = config['branch']
    hook = incoming if incoming is not None else dict(os.environ)
    entry = state['branches'].get(WORK_BRANCH)
    if not entry or entry['clean'] != old:
        raise Refused('Ветка изменилась. Выполните git pull --rebase и повторите push.')
    if git(CLEAN, 'merge-base', '--is-ancestor', old, new, env=hook, check=False).returncode:
        raise Refused('Разрешено только продолжение ветки без перезаписи истории.')
    commits = output(CLEAN, 'rev-list', '--reverse', f'{old}..{new}', env=hook).split()
    if not commits or len(commits) > MAX_COMMITS:
        raise Refused(f'Отправьте от 1 до {MAX_COMMITS} коммитов.')
    if output(CLEAN, 'rev-list', '--min-parents=2', f'{old}..{new}', env=hook):
        raise Refused('Коммиты слияния не принимаются. Используйте git pull --rebase.')
    url, env = remote_env(config)
    head, current = upstream_heads(config, branch)
    if incoming is None and current != entry['upstream']:
        raise Refused('Ветка изменилась. Выполните git pull --rebase и повторите push.')
    if current is None and head != entry['base']:
        raise Refused('Основная ветка обновилась. Выполните git pull --rebase и повторите push.')
    tip = entry['base']
    projected = []
    protected_paths = CommitPatch.protected(tip, content_filter) if content_filter else set()
    identity = clean_env(**IDENTITY, GIT_AUTHOR_DATE=SNAPSHOT_DATE, GIT_COMMITTER_DATE=SNAPSHOT_DATE) \
        if incoming is not None else clean_env(**IDENTITY)
    for commit in commits:
        parent = output(CLEAN, 'rev-parse', commit + '^', env=hook)
        tree = CommitPatch.apply(tip, parent, commit, hook, protected_paths, content_filter)
        message = git(CLEAN, 'log', '-1', '--format=%B', commit, env=hook).stdout
        tip = output(SOURCE, 'commit-tree', tree, '-p', tip, '-F', '-', env=identity, input=message)
        projected.append((tip, commit))
    already_sent = incoming is not None and current == tip
    if not already_sent:
        if current != entry['upstream']:
            raise Refused('Ветка изменилась. Выполните git pull --rebase и повторите push.')
        Upstream.push(url, env, branch, current, tip)
    raw_ref = 'refs/source/work' if config['readBranches'] else 'refs/source/write'
    git(SOURCE, 'update-ref', raw_ref, tip)
    state['branches'][WORK_BRANCH] = {'upstream': tip, 'base': tip, 'clean': new}
    if config['readBranches']:
        state['projectionPush'] = projected


def receive():
    updates = [line.split() for line in sys.stdin.read().splitlines() if line.strip()]
    with locked():
        config = load_config()
        key, _ = select(config)
        state = saved_state(key)
        if state is None or Path(os.environ.get('GIT_DIR', '.')).resolve() != CLEAN.resolve():
            raise Refused('Назначение репозитория изменилось. Выполните git fetch и повторите push.')
        branch = config['branch']
        if not branch or len(updates) != 1 or updates[0][2] != f'refs/heads/{WORK_BRANCH}':
            raise Refused(f'Запись разрешена только в ветку {WORK_BRANCH}, по одной ветке за push.')
        old, new = updates[0][:2]
        if new == ZERO or old == ZERO:
            raise Refused('Создание и удаление веток не разрешено.')
        export(config, state, old, new)
        save_state(state)


class BranchExport:
    def __init__(self, repo: Path, store: ProjectionStore, content_filter: ContentFilter | None) -> None:
        self.repo = repo
        self.store = store
        self.content_filter = content_filter
        self.hook = clean_env(GIT_OBJECT_DIRECTORY=str(repo / 'objects'))
        self.identity = clean_env(**IDENTITY, GIT_AUTHOR_DATE=SNAPSHOT_DATE, GIT_COMMITTER_DATE=SNAPSHOT_DATE)

    def translate(self, commit: str, parent: str, originals: list[str]) -> str:
        tip = originals[0]
        protected = CommitPatch.protected(tip, self.content_filter)
        if len(originals) == 2:
            other = originals[1]
            protected.update(CommitPatch.protected(other, self.content_filter))
            changed = git(SOURCE, 'diff-tree', '--name-only', '-r', '--no-renames', '-z', tip, other)
            if protected.intersection(changed.stdout.rstrip(b'\0').split(b'\0')) - {b''}:
                raise Refused('Скрытые файлы родителей различаются. Слияние должен проверить владелец.')
        tree = CommitPatch.apply(tip, parent, commit, self.hook, protected, self.content_filter)
        if sanitized_tree(tree, self.content_filter) != output(self.repo, 'rev-parse', commit + '^{tree}'):
            raise Refused('Результат изменился при фильтрации.')
        message = git(self.repo, 'log', '-1', '--format=%B', commit).stdout
        args = [arg for parent in originals for arg in ('-p', parent)]
        return output(SOURCE, 'commit-tree', tree, *args, '-F', '-', env=self.identity, input=message)

    def replay(self, revisions: str, new: str) -> str:
        commits = output(self.repo, 'rev-list', '--topo-order', '--reverse', '--parents', revisions)
        graph = [line.split() for line in commits.splitlines()]
        if any(len(row) not in (2, 3) for row in graph):
            raise Refused('Нужен коммит от истории проекта или слияние двух веток.')
        originals = self.store.originals({new} | {parent for _, *parents in graph for parent in parents})
        changes = {}
        for commit, *parents in graph:
            if not all(parent in originals for parent in parents):
                raise Refused('Родитель не найден в истории проекта.')
            raw = self.translate(commit, parents[0], [originals[parent] for parent in parents])
            if raw in changes:
                raise Refused('Повторяющийся коммит с другими метаданными.')
            changes[raw] = commit
            originals[commit] = raw
        self.store.save_batch(changes)
        if new not in originals:
            raise Refused('Вершина не найдена в истории проекта.')
        return originals[new]

    def publish(self, config: MirrorConfig, state: MirrorState, old: str, new: str, branch: str) -> None:
        entry = state['branches'].get(branch)
        if old != (entry['clean'] if entry else ZERO) or (not entry and len(state['branches']) >= 256):
            raise Refused('Список веток изменился или заполнен. Обновите зеркало.')
        if entry and git(self.repo, 'merge-base', '--is-ancestor', old, new, check=False).returncode:
            raise Refused('Перезапись истории запрещена.')
        tips = {item['clean'] for item in state['branches'].values()}
        parents = [arg for tip in sorted(tips) for arg in ('-p', tip)]
        boundary = output(self.repo, 'commit-tree', new + '^{tree}', *parents, '-m', 'Граница', env=self.identity)
        revisions = f'{boundary}..{new}'
        if output(self.repo, 'rev-list', '--max-count=1', revisions):
            HostPush.audit(self.repo, boundary, new)
        raw = self.replay(revisions, new)
        expected = entry['upstream'] if entry else None
        _, current = upstream_heads(config, branch)
        if current != raw:
            if current != expected or (current and git(SOURCE, 'merge-base', '--is-ancestor', current, raw,
                                                       check=False).returncode):
                raise Refused('Ветка изменилась в upstream. Обновите зеркало.')
            url, env = remote_env(config)
            Upstream.push(url, env, branch, current, raw)
        git(SOURCE, 'update-ref', f'refs/source/{branch}', raw)
        git(CLEAN, 'fetch', '-q', '--no-tags', str(self.repo), f'refs/heads/incoming:refs/heads/{branch}')
        git(SOURCE, 'fetch', '-q', '--no-tags', str(CLEAN), f'+refs/heads/{branch}:refs/export/{branch}')
        state['branches'][branch] = {'upstream': raw, 'base': raw, 'clean': new}


class HostPush:
    def __init__(self, exporter: type[BranchExport]) -> None:
        self.exporter = exporter

    def receive(self, old: str, new: str, pack: Path) -> None:
        if not HOST_DIRECT or new == ZERO or not all(re.fullmatch(r'[a-f0-9]{40}', oid) for oid in (old, new)):
            raise Refused('Некорректный запрос публикации.')
        with locked():
            config = load_config()
            policy_path = os.environ.get('GIT_HOST_CONTENT_POLICY')
            policy = ContentPolicy.load(Path(policy_path)) if policy_path else None
            key, _ = select(config, policy)
            state = saved_state(key)
            branch = os.environ.get('GIT_HOST_BRANCH', WORK_BRANCH)
            rules = config['rules']
            if state is None:
                raise Refused('Зеркало ожидает синхронизации.')
            if rules:
                if not os.environ.get('GIT_HOST_STORE') or not rules.allows(branch, writing=True):
                    raise BranchDenied('Запись в эту ветку запрещена.')
            elif not config['branch'] or branch != WORK_BRANCH or old == ZERO:
                raise WorkOnly('Запись разрешена только в ветку work.')
            target = branch if rules else config['branch']
            HostPush.verify_target({**config, 'branch': target})
            entry = state['branches'].get(branch)
            if entry and entry['clean'] == new and ref(CLEAN, f'refs/heads/{branch}') == new:
                _, remote = upstream_heads(config, target)
                if remote == entry['upstream']:
                    return
            with tempfile.TemporaryDirectory(dir=ROOT / 'tmp') as temporary:
                repo = Path(temporary) / 'incoming.git'
                self.import_pack(repo, pack)
                git(repo, 'update-ref', 'refs/heads/incoming', new)
                self.check_projection(repo, new)
                content_filter = ContentFilter(policy) if policy else None
                if rules:
                    with ProjectionStore.open() as store:
                        self.exporter(repo, store, content_filter).publish(config, state, old, new, branch)
                    save_state(state)
                    return
                HostPush.audit(repo, old, new)
                hook_env = clean_env(GIT_OBJECT_DIRECTORY=str(repo / 'objects'))
                export(config, state, old, new, incoming=hook_env, content_filter=content_filter)
                git(CLEAN, 'fetch', '-q', '--no-tags', '--no-write-fetch-head',
                    str(repo), 'refs/heads/incoming:refs/heads/work')
                save_state(state)

    @staticmethod
    def check_projection(repo: Path, new: str) -> None:
        settings = json.loads(CONFIG.read_bytes())
        if not settings.get('projectionGate'):
            return
        # Не отправлять в upstream изменения, которые обязательная проверка
        # отклонит при повторной выдаче гостю. Раскрываем alternates локально.
        from host.git_projection import Gate, Denied
        draft = repo.parent / 'candidate.git'
        env = clean_env(GIT_ALLOW_PROTOCOL='file', GIT_NO_REPLACE_OBJECTS='1')
        git(ROOT, 'init', '-q', '--bare', '--template=', '--initial-branch=main', str(draft), env=env)
        git(draft, 'fetch', '-q', '--no-tags', '--no-write-fetch-head', str(repo),
            'refs/heads/incoming:refs/heads/main', env=env)
        try:
            Gate(settings, CONFIG.parent, 'pre-push').inspect(draft, {'main': new}, 'main')
        except Denied as denial:
            raise Refused('Проекция изменений не прошла проверку.') from denial

    @staticmethod
    def import_pack(repo: Path, pack: Path) -> None:
        git(ROOT, 'init', '-q', '--bare', '--template=', str(repo))
        alternates = repo / 'objects/info/alternates'
        alternates.write_text(str(CLEAN / 'objects') + '\n')
        with pack.open('rb') as data:
            result = subprocess.run(
                ['git', '-C', str(repo), 'index-pack', '--stdin', '--strict', '--threads=1'],
                stdin=data, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                timeout=120, env=clean_env(), preexec_fn=HostPush.limit_import,
            )
        if result.returncode:
            raise Refused('Не удалось проверить полученные объекты.')

    @staticmethod
    def verify_target(config: MirrorConfig) -> None:
        url, env = remote_env(config)
        listing = Upstream.run(SOURCE, 'ls-remote', '--symref', url, 'HEAD', url=url, env=env)
        if listing.returncode:
            raise subprocess.CalledProcessError(1, 'git')
        symbolic = listing.stdout.decode()
        match = re.search(r'^ref: (refs/heads/[^\t\n]+)\tHEAD$', symbolic, re.MULTILINE)
        if not match or match[1] == f"refs/heads/{config['branch']}":
            raise Refused('Публикация в основную ветку запрещена или основная ветка недоступна.')
        if config['branch'] in (config['baseBranch'], *config['readBranches'].values()):
            raise Refused('Публикация в базовую ветку или ветку чтения запрещена.')

    @staticmethod
    def limit_import() -> None:
        resource.setrlimit(resource.RLIMIT_AS, (768 * 1024 * 1024,) * 2)
        resource.setrlimit(resource.RLIMIT_FSIZE, (512 * 1024 * 1024,) * 2)
        resource.setrlimit(resource.RLIMIT_CPU, (120, 120))

    @staticmethod
    def audit(repo: Path, old: str, new: str) -> None:
        rule_path = os.environ.get('GIT_HOST_AUDIT_RULES')
        saved = json.loads(Path(rule_path).read_text()) if rule_path else {}
        rules = AuditRules.load(saved, json.loads(CONFIG.read_text()))
        strict = rules.strict()
        commits = output(repo, 'rev-list', '--max-count=' + str(MAX_COMMITS + 1), f'{old}..{new}').split()
        if not 1 <= len(commits) <= MAX_COMMITS:
            raise Refused(f'Отправьте от 1 до {MAX_COMMITS} коммитов.')
        for commit in commits:
            if int(output(repo, 'cat-file', '-s', commit)) > MAX_FILTERED_BLOB:
                raise Refused('Метаданные одного из коммитов слишком велики.')
            metadata = output(repo, 'cat-file', 'commit', commit)
            if AuditRules.blocking(strict.matches(metadata)):
                raise Refused('Метаданные одного из коммитов не прошли проверку публикации.')
        # Подтверждения визуальной проверки проекта действуют и для push: только
        # точная версия картинки по пути и SHA-256, только после чистой машинной проверки.
        approvals_path = os.environ.get('GIT_HOST_VISUAL_APPROVALS')
        approvals = VisualApprovals.load(Path(approvals_path), os.environ.get('GIT_HOST_STORE', '')) \
            if approvals_path else frozenset()
        result = MirrorAudit(GitAuditRepository(repo, clean_env(), f'{old}..{new}'), strict, approvals).run()
        if result['skipped'] or AuditRules.blocking([item['rule'] for item in result['findings']]):
            raise Refused('Полученные изменения не прошли проверку публикации.')


def main():
    commands = {'sync': sync, 'resolve': resolve, 'receive': receive}
    try:
        if len(sys.argv) == 2 and sys.argv[1] == 'host-locate':
            HostLocate.run()
        elif len(sys.argv) == 2 and sys.argv[1] == 'host-check-write':
            if not load_config()['branch']:
                raise Refused('Для публикации укажите разрешённую ветку записи.')
        elif len(sys.argv) == 5 and sys.argv[1] == 'host-receive':
            HostPush(BranchExport).receive(sys.argv[2], sys.argv[3], Path(sys.argv[4]))
        elif len(sys.argv) == 2 and sys.argv[1] in commands:
            commands[sys.argv[1]]()
        else:
            sys.exit('Использование: git-mirror.py sync|resolve|receive|host-receive')
    except Refused as refusal:
        print(f'agent-docker: {refusal}', file=sys.stderr)
        if isinstance(refusal, UpstreamDenied):
            sys.exit(UpstreamDenied.EXIT_CODE)
        if isinstance(refusal, MissingBranch):
            sys.exit(MissingBranch.EXIT_CODE)
        if isinstance(refusal, UpstreamUnavailable) and refusal.tls:
            sys.exit(UpstreamUnavailable.TLS_EXIT_CODE)
        sys.exit(refusal.EXIT_CODE)
    except Exception:
        print('agent-docker: Git-шлюз не смог обработать запрос.', file=sys.stderr)
        sys.exit(1)


if __name__ == '__main__':
    main()
