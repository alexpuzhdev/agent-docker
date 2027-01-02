"""Каталог Git-проектов одной ВМ на хосте и публичный манифест для шлюза.

Каталог — единственный источник настроек нескольких назначений. Он лежит в
приватном каталоге хоста и хранит провайдера, адрес, токен и ветки каждого
проекта. Манифест содержит нейтральный алиас, идентификатор хранилища,
флаг записи, гостевые правила веток и настройки рабочей папки.

У каждого проекта своё хранилище с той же раскладкой, что у прежнего режима
с одним репозиторием: приватная часть с движком зеркала, правилами фильтрации
и аудита, блокировкой и состоянием, и публичная часть с указателем current и
проверенными снимками view-*. Поэтому публикацию одного хранилища делает тот
же код manage.sh, что и раньше, а изоляцию обеспечивают раздельные каталоги,
блокировки и секреты движка.

Команды для интерфейса настроек (/settings → Git-шлюз) и для manage.sh:

    list                      JSON со всеми проектами без токенов
    add                       JSON проекта на stdin, токен — через --token-fd
    update ALIAS              JSON изменяемых полей на stdin, токен — через --token-fd
    remove ALIAS
    rules ALIAS filter|audit|replace  JSON правил на stdin
    ca ALIAS set|clear        доверенный CA проекта (PEM на stdin) или системный набор
    status                    текст для atrice git status
    migrate                   явный перенос прежнего /project.git в каталог
    rollback                  обратный перенос в прежний режим

Служебные команды manage.sh: stores, materialize, record, publish, store-of,
authorize-receive, has-writable.
"""

import argparse
import fcntl
import getpass
import hashlib
import importlib.util
import json
import os
import re
import secrets
import shutil
import ssl
import subprocess
import sys
import tempfile
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from types import ModuleType
from typing import Any, TypedDict
from urllib.parse import urlsplit

# Соседний модуль аудита. Пакетный импорт (from v2.host import git_projects)
# берёт его относительно пакета; запуск файлом (manage.sh) и импорт с
# каталогом v2/host в sys.path — по имени модуля. Цикла импорта нет:
# git_audit не импортирует каталог проектов.
try:
    from . import git_audit, git_projection
    from .chat_contracts import Claims, SnapshotCatalog, SnapshotOrigin, SnapshotRecord
    from .chat_grants import ChatGrants
except ImportError:
    import git_audit
    import git_projection
    from chat_contracts import Claims, SnapshotCatalog, SnapshotOrigin, SnapshotRecord
    from chat_grants import ChatGrants

V2 = Path(__file__).resolve().parents[1]
GUEST_BASE = 'http://git.agent-docker.test'


class SettingsRefused(Exception):
    """Отказ в изменении настроек с понятным оператору объяснением."""


def public_proof(approval: dict[str, Any] | None) -> dict[str, str]:
    if not approval:
        raise SettingsRefused('Не подтверждена проверка проекции.')
    return {key: approval[key] for key in ('generation', 'refsSha256')}


def request_digest(alias: str, store: str, proof: dict[str, str], access: dict[str, object],
                   write: bool, dedicated: bool) -> str:
    """Те же поля и порядок, что у projectionProbe в git-gateway.cjs."""
    data = [alias, store, proof['generation'], proof['refsSha256'], write, dedicated,
            access['base'], access['read'], access['write'], access['taskBranch'], access['workspace']]
    return git_projection.digest(json.dumps(data, ensure_ascii=False, separators=(',', ':')).encode())


class MirrorEngine:
    """Проверки настройки из движка зеркала: одна реализация на оба режима."""

    _module: ModuleType | None = None

    @classmethod
    def module(cls) -> ModuleType:
        """git-mirror.py загружается по пути файла (дефис в имени) и лениво:
        при загрузке движок читает переменные окружения зеркала."""
        if cls._module is None:
            if str(V2) not in sys.path:
                sys.path.insert(0, str(V2))
            spec = importlib.util.spec_from_file_location('atrice_git_mirror', V2 / 'git-mirror.py')
            assert spec is not None and spec.loader is not None
            module = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(module)
            cls._module = module
        return cls._module

    @classmethod
    def validate(cls, settings: dict[str, object]) -> None:
        try:
            cls.module().parse_config(settings)
        except ValueError as error:
            if 'branchRules' in settings:
                raise SettingsRefused(str(error)) from error
            raise SettingsRefused('Некорректный провайдер, адрес, репозиторий, токен или ветки чтения.') from error

    @classmethod
    def validate_filter(cls, path: Path) -> None:
        try:
            cls.module().ContentPolicy.load(path)
        except (ValueError, OSError) as error:
            raise SettingsRefused(f'Правила фильтрации отклонены: {error}') from error

    @classmethod
    def validate_audit(cls, text: str, settings: dict[str, object]) -> None:
        try:
            git_audit.AuditRules.load(json.loads(text), settings)
        except ValueError as error:
            raise SettingsRefused(f'Правила аудита отклонены: {error}') from error


@dataclass
class Project:
    """Одно назначение: нейтральный алиас и скрытая от гостя настройка."""

    ALIAS = re.compile(r'[a-z](?:[a-z0-9-]{0,30}[a-z0-9])?')
    STORE = re.compile(r'[0-9a-f]{16}')
    # Тот же шаблон, что UPSTREAM_BRANCH в git-mirror.py.
    BRANCH = re.compile(r'(?!.*\.\.)(?!.*\.lock(?:/|$))'
                        r'(?:[a-zA-Z0-9](?:[a-zA-Z0-9_.-]*[a-zA-Z0-9_-])?/)*'
                        r'[a-zA-Z0-9](?:[a-zA-Z0-9_.-]*[a-zA-Z0-9_-])?')
    LEGACY_ALIAS = 'project'
    PROVIDER_WORDS = ('github', 'gitlab')
    GENERIC_HOST_LABELS = frozenset({'com', 'org', 'net', 'www', 'io', 'dev', 'app', 'ru', 'invalid', 'test',
                                     'example', 'localhost', 'local', 'cloud', 'online'})

    store: str
    alias: str
    settings: dict[str, object]

    @classmethod
    def from_saved(cls, entry: object) -> 'Project':
        if not isinstance(entry, dict) or set(entry) != {'store', 'alias', 'settings'}:
            raise SettingsRefused('Каталог Git-проектов повреждён.')
        store, alias, settings = entry['store'], entry['alias'], entry['settings']
        if (not isinstance(store, str) or not cls.STORE.fullmatch(store) or not isinstance(alias, str) or
                not cls.ALIAS.fullmatch(alias) or not isinstance(settings, dict)):
            raise SettingsRefused('Каталог Git-проектов повреждён.')
        MirrorEngine.validate(settings)
        return cls(store, alias, settings)

    @classmethod
    def settings_from_request(cls, request: dict[str, object], token: str) -> dict[str, object]:
        """Переводит запрос интерфейса в формат repository.json прежнего режима."""
        allowed = {'alias', 'provider', 'origin', 'repository', 'write', 'writeBranch', 'readBranches', 'baseBranch'}
        allowed.update(('branchRules', 'profile', 'workspace', 'taskBranch', 'projectionGate'))
        if set(request) - allowed:
            raise SettingsRefused('Разрешены поля: ' + ', '.join(sorted(allowed)) + '.')
        provider = request.get('provider', 'github')
        origin = request.get('origin')
        repository = request.get('repository')
        write = request.get('write', False)
        branch = request.get('writeBranch', '') or ''
        reads = request.get('readBranches', {}) or {}
        base = request.get('baseBranch') or None
        if base is not None and (not isinstance(base, str) or len(base) > 120 or not cls.BRANCH.fullmatch(base)):
            raise SettingsRefused('Базовая ветка пишется как в репозитории, например test или release/1.0.')
        if provider == 'github':
            if origin not in (None, '', 'https://github.com'):
                raise SettingsRefused('Адрес сервера задаётся только для GitLab.')
            origin = 'https://github.com'
        elif provider == 'gitlab':
            if not isinstance(origin, str) or not origin:
                raise SettingsRefused('Для GitLab укажите адрес сервера, например https://gitlab.example.com.')
            origin = origin.rstrip('/')
        else:
            raise SettingsRefused('Провайдер может быть github или gitlab.')
        if not isinstance(write, bool):
            raise SettingsRefused('Поле write принимает true или false.')
        if not isinstance(request.get('projectionGate', False), bool):
            raise SettingsRefused('Поле projectionGate принимает true или false.')
        if write and request.get('branchRules') is None and (
                not isinstance(branch, str) or len(branch) > 120 or branch in ('main', 'master') or
                not cls.BRANCH.fullmatch(branch)):
            raise SettingsRefused('Для записи укажите отдельную ветку, например agent/task. main и master запрещены.')
        if write and isinstance(reads, dict) and (branch == base or branch in reads.values()):
            raise SettingsRefused('Ветка записи не может совпадать с базовой веткой или веткой чтения.')
        settings: dict[str, object] = {
            'provider': provider, 'origin': origin,
            ('project' if provider == 'gitlab' else 'repository'): repository,
            'token': token, 'write': write, 'writeBranch': branch if write else '',
        }
        if request.get('branchRules') is not None:
            settings['branchRules'] = request['branchRules']
        if request.get('projectionGate'):
            settings['projectionGate'] = True
        if request.get('profile'):
            settings['profile'] = request['profile']
        if reads:
            settings['readBranches'] = reads
        if base is not None:
            settings['baseBranch'] = base
        for field in ('workspace', 'taskBranch'):
            if not isinstance(request.get(field, ''), str):
                raise SettingsRefused('Имя папки и ветка задачи должны быть строками.')
            if request.get(field):
                settings[field] = request[field]
        MirrorEngine.validate(settings)
        return settings

    @property
    def repository(self) -> str:
        value = self.settings.get('project', self.settings.get('repository'))
        assert isinstance(value, str)
        return value

    @property
    def provider(self) -> str:
        return str(self.settings.get('provider', 'github'))

    @property
    def origin(self) -> str:
        return str(self.settings.get('origin', 'https://github.com'))

    @property
    def writable(self) -> bool:
        """Запись открыта ровно тогда, когда её примет движок зеркала."""
        config = MirrorEngine.module().parse_config(self.settings)
        return bool(config['branch'] or (config['rules'] and config['rules'].write))

    def write_targets(self) -> list[tuple[str, str, str, str]]:
        if not self.writable:
            return []
        rules = MirrorEngine.module().parse_config(self.settings)['rules']
        branches = rules.write if rules else [str(self.settings['writeBranch'])]
        return [(self.provider, self.origin.casefold(), self.repository.casefold(), branch) for branch in branches]

    @staticmethod
    def conflict(first: tuple[str, str, str, str], second: tuple[str, str, str, str]) -> bool:
        return first[:3] == second[:3] and MirrorEngine.module().BranchRules.overlap(first[3], second[3])

    def revealing_words(self) -> set[str]:
        words = set(self.PROVIDER_WORDS)
        parts = urlsplit(self.origin)
        for label in (parts.hostname or '').split('.'):
            if label not in self.GENERIC_HOST_LABELS:
                words.add(label)
        for piece in re.split(r'[/._-]+', (parts.path + '/' + self.repository).casefold()):
            words.add(piece)
        return {word for word in words if len(word) >= 2}

    def check_alias(self) -> None:
        if not self.ALIAS.fullmatch(self.alias):
            raise SettingsRefused('Алиас: строчные латинские буквы, цифры и дефис, до 32 символов, с буквы.')
        if self.alias == self.LEGACY_ALIAS:
            return
        for word in self.revealing_words():
            if self.alias == word or (len(word) >= 4 and word in self.alias):
                raise SettingsRefused('Алиас не должен повторять провайдера, сервер, владельца или имя репозитория.')

    def guest_access(self) -> dict[str, object]:
        if 'chatRefs' in self.settings:
            return ChatGrants.access(self.settings)
        config = MirrorEngine.module().parse_config(self.settings)
        rules = config['rules']
        read = list(rules.read) if rules else list(config['readBranches'])
        write = list(rules.write) if rules else (['work'] if config['branch'] else [])
        return {
            'base': config['baseBranch'] if rules else 'main', 'read': read, 'write': write,
            'workspace': self.settings.get('workspace', ''), 'taskBranch': self.settings.get('taskBranch', ''),
        }

    def check_workspace(self) -> None:
        group = self.settings.get('workspace', '')
        if not isinstance(group, str):
            raise SettingsRefused('Для рабочей папки нужно нейтральное имя в формате алиаса.')
        if group:
            Project(self.store, group, self.settings).check_alias()
        task = self.settings.get('taskBranch', '')
        rules = MirrorEngine.module().BranchRules((), tuple(self.guest_access()['write']))
        if not isinstance(task, str) or (task and not rules.allows(task, writing=True)):
            raise SettingsRefused('Для worktree нужна разрешённая ветка записи. Проверьте настройку рабочей папки.')

    def summary(self) -> dict[str, object]:
        reads = self.settings.get('readBranches', {})
        return {
            'alias': self.alias, 'provider': self.provider, 'origin': self.origin, 'repository': self.repository,
            'write': self.writable, 'writeBranch': self.settings.get('writeBranch') if self.writable else '',
            'readBranches': reads, 'baseBranch': self.settings.get('baseBranch', ''),
            **{key: self.settings[key] for key in ('branchRules', 'profile', 'projectionGate') if key in self.settings},
            **{key: self.settings[key] for key in ('workspace', 'taskBranch') if key in self.settings},
            'guestUrl': f'{GUEST_BASE}/{self.alias}.git',
        }

    def saved(self) -> dict[str, object]:
        return {'store': self.store, 'alias': self.alias, 'settings': self.settings}


@dataclass
class StoreStatus:
    """Итог последней синхронизации хранилища, видимый только оператору.

    ok — последняя попытка удалась; stale — upstream временно недоступен,
    выдаётся последняя проверенная копия только для чтения; failed — проверенной
    копии ещё нет; revoked — провайдер отказал в доступе, выдача выключена;
    pending — синхронизации ещё не было.
    """

    STATES = ('pending', 'ok', 'stale', 'failed', 'revoked')
    # Причина последней неудачи: сеть или ответ 5xx, тайм-аут, проверка
    # сертификата, подтверждённый отказ провайдера, шаг публикации на хосте.
    REASONS = ('', 'network', 'timeout', 'tls', 'denied', 'publish', 'branch', 'projection')

    state: str = 'pending'
    view_digest: str = ''
    last_success: str = ''
    last_attempt: str = ''
    reason: str = ''
    approval: dict[str, Any] | None = None

    @classmethod
    def load(cls, path: Path) -> 'StoreStatus':
        try:
            saved = json.loads(path.read_text())
        except (OSError, ValueError):
            return cls()
        if not isinstance(saved, dict) or saved.get('state') not in cls.STATES:
            return cls()
        values = [saved.get(key, '') for key in ('viewDigest', 'lastSuccess', 'lastAttempt', 'reason')]
        if not all(isinstance(value, str) for value in values) or values[3] not in cls.REASONS:
            return cls()
        approval = saved.get('approval')
        return cls(saved['state'], *values, approval if isinstance(approval, dict) else None)

    def save(self, path: Path) -> None:
        AtomicFile.write_json(path, {
            'state': self.state, 'viewDigest': self.view_digest,
            'lastSuccess': self.last_success, 'lastAttempt': self.last_attempt, 'reason': self.reason,
            **({'approval': self.approval} if self.approval else {}),
        })

    @property
    def serves(self) -> bool:
        return self.state in ('ok', 'stale')


class AtomicFile:
    @staticmethod
    def write_json(path: Path, value: object) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        descriptor, draft = tempfile.mkstemp(dir=path.parent, prefix=f'.{path.name}.')
        try:
            with os.fdopen(descriptor, 'w', encoding='utf8') as handle:
                json.dump(value, handle, ensure_ascii=False, indent=2)
                handle.write('\n')
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(draft, path)
        except BaseException:
            Path(draft).unlink(missing_ok=True)
            raise

    @staticmethod
    @contextmanager
    def locked(path: Path, blocking: bool = True) -> Iterator[bool]:
        path.parent.mkdir(parents=True, exist_ok=True)
        with open(path, 'a') as handle:
            try:
                fcntl.flock(handle, fcntl.LOCK_EX | (0 if blocking else fcntl.LOCK_NB))
            except BlockingIOError:
                yield False
                return
            yield True


class TrustAnchor:
    """Доверенный CA проекта: только сертификаты в PEM, без ключей."""

    LIMIT = 256 * 1024
    BLOCK = re.compile(r'-----BEGIN ([A-Z0-9 ]+)-----')

    @classmethod
    def validate(cls, text: str) -> str:
        if not text.strip() or len(text.encode()) > cls.LIMIT:
            raise SettingsRefused('Ожидается PEM с сертификатами CA, не больше 256 КБ.')
        kinds = set(cls.BLOCK.findall(text))
        if kinds != {'CERTIFICATE'}:
            raise SettingsRefused('В файле CA допускаются только блоки CERTIFICATE.')
        try:
            context = ssl.create_default_context(cadata=text)
        except (ssl.SSLError, ValueError):
            raise SettingsRefused('Сертификаты CA не читаются.') from None
        if not context.get_ca_certs():
            raise SettingsRefused('В файле нет сертификата CA.')
        return text if text.endswith('\n') else text + '\n'


class WriteClaims(Claims):
    """Ветка upstream открыта для записи не более чем в одном проекте на всём хосте.

    Отдельного реестра нет: источник истины — каталоги проектов и прежние
    настройки всех ВМ в общем каталоге состояния. Проверка идёт под общей
    блокировкой хоста, поэтому параллельные изменения разных ВМ не могут обе
    открыть запись в одну ветку. Каталог другой ВМ, который не читается,
    закрывает запись: тогда нельзя доказать, что конфликта нет.
    """

    def __init__(self, vm_state: Path) -> None:
        self.vm_state = vm_state
        self.root = vm_state.parent
        self.lock_path = self.root / '.git-write-claims.lock'

    @contextmanager
    def locked(self) -> Iterator[None]:
        with AtomicFile.locked(self.lock_path):
            yield

    def foreign(self) -> dict[tuple[str, str, str, str], str]:
        claims: dict[tuple[str, str, str, str], str] = {}
        for other in sorted(self.root.iterdir()):
            if other == self.vm_state or not other.is_dir() or other.name.startswith('.'):
                continue
            catalog = other / 'git-host-private' / 'projects.json'
            legacy = other / 'git' / 'repository.json'
            try:
                if catalog.is_file():
                    projects = ProjectCatalog(other).active()
                    targets = [target for project in projects for target in project.write_targets()]
                elif legacy.is_file():
                    targets = Project('0' * 16, Project.LEGACY_ALIAS, json.loads(legacy.read_text())).write_targets()
                else:
                    continue
            except (OSError, ValueError, SettingsRefused):
                raise SettingsRefused(f'Настройки Git ВМ {other.name} не читаются: запись закрыта, '
                                      'пока нельзя проверить, что ветка не занята.') from None
            for target in targets:
                claims[target] = other.name
        return claims

    def check(self, projects: list['Project']) -> None:
        if not any(project.writable for project in projects):
            return
        foreign = self.foreign()
        for project in projects:
            owner = next((name for target in project.write_targets() for other, name in foreign.items()
                          if Project.conflict(target, other)), None)
            if owner is not None:
                raise SettingsRefused(f'Эта ветка upstream уже открыта для записи в ВМ {owner}. '
                                      'Запись в одну ветку разрешена только одному проекту на хосте.')


class CredentialProfiles:
    @staticmethod
    def encode(projects: list[Project]) -> dict[str, object]:
        profiles = {}
        entries = []
        for project in projects:
            settings = project.settings.copy()
            name = settings.get('profile')
            if name:
                profiles[name] = {'origin': project.origin, 'provider': project.provider,
                                  'token': settings.pop('token')}
            entries.append({**project.saved(), 'settings': settings})
        return {'projects': entries, **({'profiles': profiles} if profiles else {})}

    @staticmethod
    def decode(saved: dict[str, object]) -> list[Project]:
        profiles = saved.get('profiles', {})
        if not isinstance(profiles, dict):
            raise SettingsRefused('Каталог профилей повреждён.')
        projects = []
        entries = saved['projects']
        assert isinstance(entries, list)
        for entry in entries:
            settings = entry.get('settings') if isinstance(entry, dict) else None
            if isinstance(settings, dict) and 'profile' in settings:
                name = settings['profile']
                profile = profiles.get(name) if isinstance(name, str) and Project.ALIAS.fullmatch(name) else None
                if not isinstance(profile, dict) or not isinstance(settings.get('profileRevision'), str) or any(
                        settings.get(key) != profile.get(key)
                        for key in ('provider', 'origin')):
                    raise SettingsRefused('Профиль не соответствует серверу проекта.')
                settings['token'] = profile.get('token')
            projects.append(Project.from_saved(entry))
        return projects

    @staticmethod
    def resolve(projects: list[Project], request: dict[str, object], token: str | None,
                current: Project | None = None) -> dict[str, object]:
        name = request.get('profile')
        if name not in (None, '') and (not isinstance(name, str) or not Project.ALIAS.fullmatch(name)):
            raise SettingsRefused('Имя профиля задаётся как алиас проекта.')
        group = [p for p in projects if name and p.settings.get('profile') == name]
        if group and token and current not in group:
            raise SettingsRefused('Профиль уже существует. Оставьте токен пустым для повторного использования.')
        if group:
            previous = group[0].settings
            settings = Project.settings_from_request(request, token or str(previous['token']))
            if any(settings[key] != previous[key] for key in ('origin', 'provider')):
                raise SettingsRefused('Профиль закреплён за другим сервером.')
            revision = secrets.token_hex(8) if token else previous['profileRevision']
            for project in group:
                project.settings.update(token=settings['token'], profileRevision=revision)
            settings['profileRevision'] = revision
            return settings
        if not token and current and not name and 'profile' not in current.settings:
            token = str(current.settings['token'])
        if not token:
            raise SettingsRefused('Для нового профиля или проекта нужен токен.')
        settings = Project.settings_from_request(request, token)
        if name:
            settings['profileRevision'] = secrets.token_hex(8)
        return settings


class FilterRules(TypedDict, total=False):
    exclude: list[str]
    replace: list[dict[str, str]]


class ProjectReplacements:
    @staticmethod
    def load(private: Path) -> FilterRules:
        path = private / 'filter-rules.json'
        if not path.exists():
            if (private / 'filter-required').exists():
                raise SettingsRefused('Сначала восстановите обязательный фильтр проекта.')
            return {}
        MirrorEngine.validate_filter(path)
        return json.loads(path.read_bytes())

    @classmethod
    def count(cls, private: Path) -> int:
        try:
            return len(cls.load(private).get('replace', []))
        except (SettingsRefused, OSError, ValueError):
            return -1

    @staticmethod
    def checked_pair(draft: Path, text: str) -> dict[str, str]:
        pair = json.loads(text)
        draft.write_text(json.dumps({'replace': [pair]}))
        MirrorEngine.validate_filter(draft)
        before, after = pair['from'], pair['to']
        if not before.strip() or not after.strip() or before in after:
            raise SettingsRefused('Нужны два непустых значения. Замена не должна содержать исходный фрагмент.')
        return pair

    @classmethod
    def updated(cls, private: Path, draft: Path, text: str) -> str:
        pair = cls.checked_pair(draft, text)
        rules = cls.load(private)
        pairs = rules.setdefault('replace', [])
        found = [item for item in pairs if item['from'] == pair['from']]
        if len(found) > 1:
            raise SettingsRefused('В фильтре несколько замен для одного фрагмента.')
        if found:
            found[0]['to'] = pair['to']
        else:
            pairs.append(pair)
        return json.dumps(rules, ensure_ascii=False)


class ProjectCatalog(SnapshotCatalog):
    """Проекты одной ВМ: хранение, проверки, хранилища и манифест для шлюза."""

    LIMIT = 16
    VERSION = 1
    VIEW = re.compile(r'view-[a-zA-Z0-9]{10}')
    RULE_FILES = ('filter-rules.json', 'audit-rules.json', 'filter-required', 'ca.pem', 'visual-approvals.json')

    def __init__(self, vm_state: Path) -> None:
        self.vm_state = vm_state
        self.private = vm_state / 'git-host-private'
        self.public = vm_state / 'git-host-public'
        self.path = self.private / 'projects.json'
        # Порядок блокировок: блокировка хранилища, затем каталога. Каталог
        # под своей блокировкой берёт блокировки хранилищ только без ожидания.
        self.lock_path = self.private / 'projects.lock'
        self.manifest_path = self.public / 'projects.json'
        self.disabled_flag = self.private / 'projects-disabled'
        self.chat_file = self.private / 'chat.json'

    # Хранение.

    def exists(self) -> bool:
        return self.path.is_file()

    def load(self) -> list[Project]:
        if not self.exists():
            return []
        saved = json.loads(self.path.read_text())
        if not isinstance(saved, dict) or saved.get('version') != self.VERSION or not isinstance(
                saved.get('projects'), list):
            raise SettingsRefused('Каталог Git-проектов повреждён.')
        projects = CredentialProfiles.decode(saved)
        self.check(projects)
        return projects

    def save(self, projects: list[Project]) -> None:
        self.check(projects)
        dedicated = {'dedicated': True} if self.chat_file.exists() else {}
        AtomicFile.write_json(self.path, {'version': self.VERSION, **dedicated, **CredentialProfiles.encode(projects)})

    def chat(self) -> dict[str, Any]:
        if not self.chat_file.exists():
            if self.path.is_file() and json.loads(self.path.read_text()).get('dedicated'):
                raise SettingsRefused('Не удалось проверить владельца Git. Доступ закрыт.')
            return {}
        info = self.vm_state.stat()
        state = json.loads(self.chat_file.read_text())
        if state['directory'] != [info.st_dev, info.st_ino]:
            raise SettingsRefused('Экземпляр ВМ изменился. Настройте доступ на чистой ВМ.')
        return state

    def fingerprint(self, project: Project) -> str:
        return ChatGrants.digest([project.saved(), self.content_digest(project.settings, project.store)])

    def active(self, projects: list[Project] | None = None, state: dict[str, Any] | None = None) -> list[Project]:
        if projects is None:
            projects = self.load()
        if state is None:
            state = self.chat()
        if not state:
            return projects
        assigned = []
        for project in projects:
            grant = state['grants'].get(project.store)
            if grant and grant['profile'] == self.fingerprint(project):
                settings = ChatGrants.settings(project.settings, grant)
                self.check_scope(project, grant)
                assigned.append(Project(project.store, grant['alias'], settings))
        self.check(assigned)
        return assigned

    @staticmethod
    def check_scope(project: Project, grant: dict[str, Any]) -> None:
        engine = MirrorEngine.module()
        config = engine.parse_config(project.settings)
        rules = config['rules'] or engine.BranchRules(tuple(config['readBranches'].values()),
                                                     (config['branch'],) if config['branch'] else ())
        for writing, names in ((True, grant['write']), (False, grant['read'])):
            if not all(rules.allows(name, writing=writing) for name in names):
                raise SettingsRefused('Ветка не разрешена профилем. Укажите точное имя из доступных веток.')
        if not ChatGrants.PROJECT.fullmatch(grant['alias']):
            raise SettingsRefused('Повреждено назначение Git.')
        MirrorEngine.validate(ChatGrants.settings(project.settings, grant))

    def snapshots(self) -> dict[str, SnapshotRecord]:
        path = self.private / 'snapshots.json'
        if not path.exists():
            return {}
        items = json.loads(path.read_text())
        for alias, item in items.items():
            if (not re.fullmatch(r'snap-[a-f0-9]{16}', alias) or not Project.STORE.fullmatch(item['store'])
                    or not re.fullmatch(r'vm-[0-9]{2,3}', item['origin']['vm'])
                    or not Project.STORE.fullmatch(item['origin']['store'])):
                raise SettingsRefused('Не удалось проверить сохранённые снимки Git.')
        return items

    def snapshot_gate(self, origin: SnapshotOrigin) -> git_projection.Gate:
        """Для производной копии нужны исходный профиль и его действующие правила."""
        folder = self.vm_state.parent / origin['vm']
        if (not re.fullmatch(r'vm-[0-9]{2,3}', origin['vm']) or folder.is_symlink() or
                not folder.is_dir() or (folder / 'removed').exists()):
            raise SettingsRefused('Источник снимка недоступен.')
        source = ProjectCatalog(folder)
        for project, status, served, _ in source.entries():
            if (served and project.store == origin['store'] and project.settings.get('projectionGate')
                    and source.fingerprint(project) == origin['profile']):
                return git_projection.Gate(project.settings, source.store_private(project.store), status.view_digest)
        raise SettingsRefused('Исходная проверяемая проекция отозвана или изменилась.')

    def snapshot_approved(self, record: SnapshotRecord) -> bool:
        if 'projectionGate' not in record['origin']:
            return 'approval' not in record
        try:
            view = self.published_view(record['store'])
            if not view or record['origin']['projectionGate'] is not True:
                return False
            gate = self.snapshot_gate(record['origin'])
            return git_projection.approved(self.store_public(record['store']) / view / 'clean.git',
                                           record.get('approval', {}), gate.policy, record['access'])
        except (SettingsRefused, OSError, ValueError, KeyError, TypeError, git_projection.Denied):
            return False

    def check(self, projects: list[Project]) -> None:
        snapshots = self.snapshots()
        if len(projects) + len(snapshots) > self.LIMIT:
            raise SettingsRefused(f'Можно подключить не больше {self.LIMIT} проектов.')
        aliases = set(snapshots)
        stores = {item['store'] for item in snapshots.values()}
        targets: set[tuple[str, str, str, str]] = set()
        for project in projects:
            project.check_alias()
            project.check_workspace()
            if project.alias in aliases:
                raise SettingsRefused(f'Алиас {project.alias} уже занят.')
            if project.store in stores:
                raise SettingsRefused('Каталог Git-проектов повреждён.')
            requested = project.write_targets()
            if any(Project.conflict(a, b) for a in requested for b in targets):
                raise SettingsRefused('Эта ветка upstream уже открыта для записи под другим алиасом. '
                                      'Один upstream можно подключить несколько раз, но запись в одну ветку — '
                                      'только под одним алиасом.')
            aliases.add(project.alias)
            stores.add(project.store)
            targets.update(requested)

    def find(self, projects: list[Project], alias: str) -> Project:
        for project in projects:
            if project.alias == alias:
                return project
        raise SettingsRefused(f'Проект {alias} не найден.')

    def store_private(self, store: str) -> Path:
        return self.private / 'projects' / store

    def store_public(self, store: str) -> Path:
        return self.public / 'projects' / store

    def status_path(self, store: str) -> Path:
        return self.store_private(store) / 'status.json'

    def content_digest(self, settings: dict[str, object], store: str) -> str:
        """Отпечаток настроек снимка. В обязательном режиме учитывает и смену токена.

        Снимок выдаётся гостю только под тем отпечатком, с которым он собран.
        Поэтому любое изменение назначения, веток или правил фильтрации и
        аудита снимает выдачу сразу, а не после следующей синхронизации.
        """
        visible = {key: value for key, value in settings.items() if key not in ('token', 'workspace', 'taskBranch')}
        if visible.get('write') is not True:
            visible['writeBranch'] = ''
        visible.setdefault('provider', 'github')
        visible.setdefault('origin', 'https://github.com')
        visible.setdefault('readBranches', {})
        rules = {}
        for name in ('filter-rules.json', 'audit-rules.json', 'ca.pem', 'visual-approvals.json'):
            path = self.store_private(store) / name
            rules[name] = hashlib.sha256(path.read_bytes()).hexdigest() if path.is_file() else ''
        visible['rules'] = rules
        visible['auditVersion'] = 2
        if settings.get('projectionGate'):
            visible['gate'] = git_projection.implementation()
            visible['workspace'] = settings.get('workspace')
            visible['taskBranch'] = settings.get('taskBranch')
            # Текущий токен входит в запрещённые значения правил аудита.
            visible['protectedToken'] = hashlib.sha256(str(settings['token']).encode()).hexdigest()
        return hashlib.sha256(json.dumps(visible, sort_keys=True).encode()).hexdigest()

    # Изменение настроек.

    @property
    def legacy_config(self) -> Path:
        return self.vm_state / 'git' / 'repository.json'

    @contextmanager
    def editing(self) -> Iterator[list[Project]]:
        """Чтение и запись каталога под блокировкой; манифест обновляется сразу.

        Прежняя настройка в каталог сама не переносится: для этого есть явная
        команда migrate, которая сохраняет /project.git и его историю.
        """
        with AtomicFile.locked(self.lock_path):
            if not self.exists() and (self.legacy_config.exists() or self.legacy_config.is_symlink()):
                raise SettingsRefused('Для ВМ настроен прежний Git-шлюз /project.git. Сначала перенесите его '
                                      'командой vm-git-projects migrate, затем добавляйте проекты.')
            projects = self.load()
            previous = {p.store: p.settings.get('projectionGate', False) for p in projects}
            yield projects
            self.check(projects)
            with WriteClaims(self.vm_state).locked():
                WriteClaims(self.vm_state).check(self.active(projects))
                for project in projects:
                    self.store_private(project.store).mkdir(parents=True, exist_ok=True)
                    self.store_public(project.store).mkdir(parents=True, exist_ok=True)
                self.save(projects)
                for project in projects:
                    if project.store in previous and previous[project.store] != project.settings.get('projectionGate', False):
                        StoreStatus().save(self.status_path(project.store))
            self.write_manifest()

    def add(self, request: dict[str, object], token: str | None) -> Project:
        with self.editing() as projects:
            alias = request.pop('alias', None) or self.free_alias(projects)
            if not isinstance(alias, str):
                raise SettingsRefused('Алиас должен быть строкой.')
            project = Project(secrets.token_hex(8), alias, CredentialProfiles.resolve(projects, request, token))
            projects.append(project)
        return project

    def update(self, alias: str, request: dict[str, object], token: str | None) -> Project:
        with self.editing() as projects:
            project = self.find(projects, alias)
            renamed = request.pop('alias', None)
            current = project.summary()
            merged = {key: value for key, value in current.items() if key not in ('alias', 'guestUrl')}
            if request.get('provider') == 'github' and 'origin' not in request:
                merged['origin'] = None
            if request.get('branchRules') is not None:
                merged.update(writeBranch='', readBranches={})
            merged.update(request)
            target_changed = any(merged[key] != current[key] for key in ('provider', 'origin', 'repository'))
            if target_changed and token is None and not merged.get('profile'):
                raise SettingsRefused('При смене репозитория или провайдера задайте новый токен.')
            settings = CredentialProfiles.resolve(projects, merged, token, project)
            if target_changed:
                # Новое назначение начинает с чистого хранилища: снимки и
                # правила прежнего upstream к нему не относятся.
                project.store = secrets.token_hex(8)
            project.settings = settings
            if renamed is not None:
                if not isinstance(renamed, str):
                    raise SettingsRefused('Алиас должен быть строкой.')
                project.alias = renamed
        return project

    def remove(self, alias: str) -> None:
        with self.editing() as projects:
            projects.remove(self.find(projects, alias))

    def set_rules(self, alias: str, kind: str, text: str) -> None:
        """Правила фильтрации и аудита свои у каждого проекта."""
        store = self.store_of(alias)
        private = self.store_private(store)
        with AtomicFile.locked(private / 'publish.lock'):
            project = self.project_of_store(store)
            with tempfile.TemporaryDirectory(dir=private) as scratch:
                draft = Path(scratch) / 'rules.json'
                if kind == 'replace':
                    text = ProjectReplacements.updated(private, draft, text)
                    kind = 'filter'
                draft.write_text(text)
                if kind == 'filter':
                    MirrorEngine.validate_filter(draft)
                    name = 'filter-rules.json'
                else:
                    MirrorEngine.validate_audit(text, project.settings)
                    name = 'audit-rules.json'
                os.replace(draft, private / name)
            self.publish()

    # Подтверждение визуальной проверки.

    VISUAL_FILE = 'visual-approvals.json'
    VISUAL_REQUEST = frozenset({'path', 'sha256', 'part', 'partSha256', 'note'})

    def visual_state(self, store: str) -> dict[str, object]:
        """Строгий разбор подтверждений проекта; повреждённый файл не изменяется."""
        path = self.store_private(store) / self.VISUAL_FILE
        approvals = git_audit.VisualApprovals
        if not path.exists():
            return approvals.empty()
        try:
            return approvals.parse(path.read_bytes(), store)
        except ValueError as error:
            raise SettingsRefused(f'Файл подтверждений проекта повреждён: {error} Исправьте или удалите его '
                                  'вручную; до этого публикация отклоняется.') from None

    def visual_pending(self, store: str) -> list[dict[str, object]]:
        """Картинки, которые последний аудит кандидата остановил на visual-review.
        Только идентификаторы, без содержимого."""
        report_path = self.store_private(store) / 'audit-candidate.json'
        try:
            report = json.loads(report_path.read_text())
        except (OSError, ValueError):
            raise SettingsRefused('Отчёта аудита нет: сначала выполните синхронизацию проекта.') from None
        if not isinstance(report, dict) or not isinstance(report.get('skipped'), list):
            raise SettingsRefused('Отчёт аудита повреждён: повторите синхронизацию проекта.')
        grouped: dict[tuple[str, str, str, str], dict[str, object]] = {}
        for item in report['skipped']:
            if not isinstance(item, dict) or item.get('reason') != 'visual-review' or 'sha256' not in item:
                continue
            key = (str(item['path']), str(item['sha256']), str(item['part']), str(item['partSha256']))
            entry = grouped.setdefault(key, {
                'path': key[0], 'sha256': key[1], 'part': key[2], 'partSha256': key[3],
                'object': item.get('object'), 'kind': item.get('kind'), 'approvable': bool(item.get('approvable')),
                'atTip': bool(item.get('atTip')), 'referencedBy': item.get('referencedBy', []), 'commits': []})
            entry['approvable'] = bool(entry['approvable']) and bool(item.get('approvable'))
            entry['commits'].append(item.get('commit'))  # type: ignore[union-attr]
        return list(grouped.values())

    @staticmethod
    def operator() -> str:
        name = os.environ.get('ATRICE_OPERATOR') or getpass.getuser()
        if not name or len(name) > 100 or not name.isprintable():
            raise SettingsRefused('Не удалось определить оператора: задайте ATRICE_OPERATOR.')
        return name

    def visual_request(self, request: dict[str, object]) -> tuple[tuple[str, str, str, str], str]:
        if set(request) != self.VISUAL_REQUEST:
            raise SettingsRefused('Ожидаются поля: ' + ', '.join(sorted(self.VISUAL_REQUEST)) + '.')
        if not all(isinstance(request[name], str) and request[name] for name in self.VISUAL_REQUEST):
            raise SettingsRefused('Все поля подтверждения — непустые строки.')
        note = str(request['note'])
        if len(note) > 500 or not note.isprintable():
            raise SettingsRefused('Заметка: до 500 печатных символов.')
        return (str(request['path']), str(request['sha256']), str(request['part']), str(request['partSha256'])), note

    def visual_list(self, alias: str) -> dict[str, object]:
        store = self.store_of(alias)
        with AtomicFile.locked(self.store_private(store) / 'publish.lock'):
            state = self.visual_state(store)
            pending = self.visual_pending(store)
        return {'pending': pending, 'approvals': state['approvals'], 'decisions': state['decisions']}

    def visual_decide(self, alias: str, action: str, request: dict[str, object]) -> None:
        """approve — только версия из последнего отчёта аудита, у которой машинная
        проверка чиста (approvable); revoke — только существующее подтверждение.
        Изменение подтверждений снимает проект с выдачи до повторного аудита."""
        store = self.store_of(alias)
        private = self.store_private(store)
        key, note = self.visual_request(request)
        operator = self.operator()
        approvals = git_audit.VisualApprovals
        with AtomicFile.locked(private / 'publish.lock'):
            self.project_of_store(store)
            state = self.visual_state(store)
            current = {approvals.key(item): item for item in state['approvals']}  # type: ignore[union-attr]
            now = datetime.now(timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ')
            record = {'store': store, 'path': key[0], 'sha256': key[1], 'part': key[2], 'partSha256': key[3],
                      'reason': 'visual-review'}
            if action == 'approve':
                if key in current:
                    raise SettingsRefused('Эта версия уже подтверждена.')
                pending = {(item['path'], item['sha256'], item['part'], item['partSha256']): item
                           for item in self.visual_pending(store)}
                if key not in pending:
                    raise SettingsRefused('Такой версии нет среди ожидающих визуальной проверки в последнем отчёте '
                                          'аудита. Повторите синхронизацию и проверьте путь, SHA-256 и часть.')
                if not pending[key]['approvable']:
                    raise SettingsRefused('У этой версии есть блокирующие находки или другие пропуски проверки: '
                                          'подтверждение невозможно.')
                approval = {**record, 'approvedAt': now, 'operator': operator, 'note': note}
                state['approvals'].append(approval)  # type: ignore[union-attr]
            else:
                if key not in current:
                    raise SettingsRefused('Такого подтверждения нет.')
                state['approvals'].remove(current[key])  # type: ignore[union-attr]
            decision = {**record, 'action': action, 'at': now, 'operator': operator, 'note': note}
            state['decisions'].append(decision)  # type: ignore[union-attr]
            approvals.parse(json.dumps(state).encode(), store)
            AtomicFile.write_json(private / self.VISUAL_FILE, state)
            self.publish()

    def visual_extract(self, alias: str, request: dict[str, object]) -> bytes:
        """Байты картинки для просмотра оператором на хосте: только версия из
        отчёта аудита, с проверкой SHA-256 файла и части."""
        fields = {'path', 'sha256', 'part', 'partSha256'}
        if set(request) != fields or not all(isinstance(request[name], str) for name in fields):
            raise SettingsRefused('Ожидаются поля: ' + ', '.join(sorted(fields)) + '.')
        store = self.store_of(alias)
        private = self.store_private(store)
        key = (str(request['path']), str(request['sha256']), str(request['part']), str(request['partSha256']))
        with AtomicFile.locked(private / 'publish.lock'):
            saved = self.visual_state(store)['approvals']
            approved = {git_audit.VisualApprovals.key(item) for item in saved}  # type: ignore[union-attr]
            pending = {(item['path'], item['sha256'], item['part'], item['partSha256']): item
                       for item in self.visual_pending(store)}
            if key not in pending and key not in approved:
                raise SettingsRefused('Такой версии нет в последнем отчёте аудита и среди подтверждений.')
            data = None
            env = {'PATH': os.environ.get('PATH', '/usr/bin:/bin'), 'GIT_CONFIG_NOSYSTEM': '1',
                   'GIT_CONFIG_GLOBAL': os.devnull}
            objects = [str(pending[key]['object'])] if key in pending else []
            for clean in sorted((private / 'engine').glob('mirrors/*/clean.git')):
                for oid in objects or []:
                    result = subprocess.run(['git', '-C', str(clean), 'cat-file', 'blob', oid], env=env,
                                            capture_output=True, timeout=60)
                    if result.returncode == 0 and len(result.stdout) <= git_audit.MAX_BINARY_BYTES:
                        data = result.stdout
                        break
                if data is not None:
                    break
            if data is None or hashlib.sha256(data).hexdigest() != key[1]:
                raise SettingsRefused('Версия файла не найдена в зеркале проекта или изменилась.')
            part = git_audit.INSPECT.BlobInspector.extract_part(data, key[2])  # type: ignore[attr-defined]
            if part is None or hashlib.sha256(part).hexdigest() != key[3]:
                raise SettingsRefused('Часть файла не найдена или её содержимое не совпадает с отчётом.')
            return part

    def set_ca(self, alias: str, action: str, text: str) -> None:
        """Доверенный CA свой у каждого проекта и входит в отпечаток снимка."""
        store = self.store_of(alias)
        private = self.store_private(store)
        with AtomicFile.locked(private / 'publish.lock'):
            self.project_of_store(store)
            if action == 'clear':
                (private / 'ca.pem').unlink(missing_ok=True)
            else:
                pem = TrustAnchor.validate(text)
                with tempfile.TemporaryDirectory(dir=private) as scratch:
                    draft = Path(scratch) / 'ca.pem'
                    draft.write_text(pem)
                    os.replace(draft, private / 'ca.pem')
            self.publish()

    def free_alias(self, projects: list[Project]) -> str:
        taken = {project.alias for project in projects}
        for number in range(1, self.LIMIT + 1):
            if f'p{number}' not in taken:
                return f'p{number}'
        raise SettingsRefused(f'Можно подключить не больше {self.LIMIT} проектов.')

    # Синхронизация и публикация.

    def materialize(self, store: str, begin_sync: bool = False) -> Path:
        """Записывает настройку хранилища для движка. Вызывается под блокировкой хранилища."""
        project = next((item for item in self.active() if item.store == store), None)
        if project is None:
            raise SettingsRefused('У проекта нет действующего назначения.')
        if begin_sync and project.settings.get('projectionGate'):
            # Даже SIGKILL во время проверки не должен оставить прежнюю выдачу.
            status = StoreStatus.load(self.status_path(store))
            status.state, status.approval, status.reason = 'pending', None, ''
            status.save(self.status_path(store))
            self.publish()
        path = self.store_private(store) / 'repository.json'
        AtomicFile.write_json(path, project.settings)
        return path

    def project_of_store(self, store: str) -> Project:
        for project in self.load():
            if project.store == store:
                return project
        raise SettingsRefused('Проект снят с назначения.')

    def projection(self, store: str, config: Path, engine: Path, candidate: Path, approval: Path,
                   verify: bool) -> None:
        settings = json.loads(config.read_bytes())
        project = next((p for p in self.active() if p.store == store), None)
        if project is None or settings != project.settings:
            raise SettingsRefused('Назначение изменилось. Синхронизируйте заново.')
        if not settings.get('projectionGate'):
            return
        policy = self.content_digest(settings, store)
        refs, sources = git_projection.projected_heads(engine, settings, verify)
        access = [project.alias, project.guest_access()]
        if verify:
            result = json.loads(approval.read_bytes())
            if (not git_projection.approved(candidate, result, policy, access) or sources != result['sources']
                    or git_projection.Repository(candidate).refs()[1] != refs):
                raise git_projection.Denied('revision')
            return
        gate = git_projection.Gate(settings, self.store_private(store), policy)
        base = settings['baseBranch'] if 'branchRules' in settings and 'chatRefs' not in settings else 'main'
        result = gate.inspect(candidate, refs, base, access)
        if policy != self.content_digest(settings, store):
            raise git_projection.Denied('policy')
        AtomicFile.write_json(approval, {**result, 'sources': sources})

    def record(self, store: str, outcome: str, config: Path | None = None, reason: str = '',
               approval: Path | None = None) -> None:
        """Итог синхронизации. Успех записывается под блокировкой хранилища,
        с настройкой, по которой собран снимок, и действующими правилами.

        Временный сбой оставляет последнюю проверенную копию (stale). Отзыв
        держится, пока синхронизация снова не пройдёт: временный сбой после
        отзыва выдачу не возвращает."""
        path = self.status_path(store)
        status = StoreStatus.load(path)
        now = datetime.now(timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ')
        status.last_attempt = now
        project = self.project_of_store(store)
        gated = bool(project.settings.get('projectionGate'))
        status.approval = None
        if outcome == 'ok':
            if config is None:
                raise SettingsRefused('Для успешной синхронизации нужна использованная настройка.')
            status.state = 'ok'
            settings = json.loads(config.read_bytes())
            if settings.get('projectionGate', False) != gated:
                raise SettingsRefused('Во время синхронизации изменился режим проверки.')
            status.view_digest = self.content_digest(settings, store)
            if gated:
                # Для чата исходное имя профиля и права отличаются от тех,
                # которые действительно получит гость.
                active = next((p for p in self.active() if p.store == store), None)
                if active is None or settings != active.settings:
                    raise SettingsRefused('Назначение изменилось. Синхронизируйте заново.')
                view = self.published_view(store)
                if not view or not approval or settings.get('projectionGate') is not True:
                    raise SettingsRefused('Нет разрешения на выдачу этой проекции.')
                proof = json.loads(approval.read_bytes())
                if not isinstance(proof, dict) or not git_projection.approved(
                        self.store_public(store) / view / 'clean.git', proof, status.view_digest,
                        [active.alias, active.guest_access()]):
                    raise SettingsRefused('Не подтверждена проверка этой версии проекции.')
                status.approval = proof
            status.last_success = now
            status.reason = ''
        elif outcome == 'revoked':
            status.state = 'revoked'
            status.reason = 'denied'
        else:
            if reason not in StoreStatus.REASONS or reason in ('', 'denied'):
                reason = 'network'
            if status.state != 'revoked':
                status.state = 'stale' if status.last_success and not gated else 'failed'
                status.reason = reason
        status.save(path)
        self.publish()

    def published_view(self, store: str) -> str | None:
        try:
            view = (self.store_public(store) / 'current').read_text().strip()
        except OSError:
            return None
        return view if self.VIEW.fullmatch(view) and (self.store_public(store) / view / 'clean.git').is_dir() else None

    def entries(self) -> list[tuple[Project, StoreStatus, bool, bool]]:
        """Проект, его состояние, выдаётся ли он гостю и разрешена ли запись."""
        rows = []
        enabled = not self.disabled_flag.exists()
        for project in self.active():
            status = StoreStatus.load(self.status_path(project.store))
            view = self.published_view(project.store)
            served = (status.serves and enabled and (status.state == 'ok' or 'chatRefs' not in project.settings)
                      and status.view_digest == self.content_digest(project.settings, project.store)
                      and view is not None)
            if served and view and project.settings.get('projectionGate'):
                served = status.state == 'ok' and git_projection.approved(
                    self.store_public(project.store) / view / 'clean.git', status.approval or {}, status.view_digest,
                    [project.alias, project.guest_access()])
            rows.append((project, status, served, served and status.state == 'ok' and project.writable))
        return rows

    def publish(self) -> None:
        """Пересобирает манифест шлюза и убирает хранилища снятых проектов."""
        with AtomicFile.locked(self.lock_path):
            self.write_manifest()

    def projection_access(self, alias: str, generation: str, fingerprint: str) -> None:
        """Повторная сверка по закрытому каталогу при каждом HTTP-запросе."""
        with AtomicFile.locked(self.lock_path):
            for project, status, served, writable in self.entries():
                if project.alias != alias or not served or not project.settings.get('projectionGate'):
                    continue
                proof = public_proof(status.approval)
                expected = request_digest(alias, project.store, proof, project.guest_access(),
                                          writable, 'chatRefs' in project.settings)
                if proof['generation'] == generation and expected == fingerprint:
                    git_projection.projection_scanner.binary()
                    return
            snapshot = self.snapshots().get(alias)
            if (snapshot and not self.disabled_flag.exists() and snapshot['origin'].get('projectionGate')
                    and self.snapshot_approved(snapshot)):
                proof = public_proof(snapshot.get('approval'))
                expected = request_digest(alias, snapshot['store'], proof, snapshot['access'], True, False)
                if proof['generation'] == generation and expected == fingerprint:
                    git_projection.projection_scanner.binary()
                    return
        raise SettingsRefused('Нет разрешения на выдачу этой ревизии.')

    def set_delivery(self, enabled: bool) -> None:
        """Выключение снимает с выдачи все алиасы сразу и держится до явного включения."""
        with AtomicFile.locked(self.lock_path):
            if enabled:
                self.disabled_flag.unlink(missing_ok=True)
            else:
                self.disabled_flag.touch()
            self.write_manifest()

    def write_manifest(self) -> None:
        """Вызывается под блокировкой каталога. Манифест заменяется атомарно:
        шлюз видит либо прежний, либо новый набор алиасов целиком."""
        projects: dict[str, dict[str, object]] = {}
        profiles = self.load()
        stores = {item.store for item in profiles}
        # Отдельная отметка хранилища блокирует также возврат старого
        # манифеста вместе с прежним, ещё не проверенным current.
        for item in profiles:
            if item.settings.get('projectionGate'):
                (self.store_public(item.store) / '.projection-required').touch()
        for project, status, served, writable in self.entries():
            if served:
                projects[project.alias] = {'store': project.store, 'write': writable, 'access': project.guest_access()}
                if 'chatRefs' in project.settings:
                    projects[project.alias]['dedicated'] = True
                if project.settings.get('projectionGate'):
                    # Иначе старый шлюз мог бы проигнорировать добавочное поле.
                    projects[project.alias]['store'] = 'checked-' + project.store
                    projects[project.alias]['projection'] = public_proof(status.approval)
                else:
                    # Отмена через настройки вступает в силу только после
                    # формирования новой публикации без строгого режима.
                    (self.store_public(project.store) / '.projection-required').unlink(missing_ok=True)
        for alias, snapshot in self.snapshots().items():
            store = snapshot['store']
            stores.add(store)
            if not self.disabled_flag.exists() and self.published_view(store) and self.snapshot_approved(snapshot):
                projects[alias] = {'store': store, 'write': True, 'access': snapshot['access']}
                if snapshot['origin'].get('projectionGate'):
                    (self.store_public(store) / '.projection-required').touch()
                    projects[alias]['store'] = 'checked-' + store
                    projects[alias]['projection'] = public_proof(snapshot.get('approval'))
        AtomicFile.write_json(self.manifest_path, {'version': self.VERSION, 'projects': projects})
        self.collect_garbage(stores)

    def collect_garbage(self, keep: set[str]) -> None:
        """Удаляет хранилища снятых проектов. Занятое хранилище ждёт следующего раза."""
        for parent in (self.private / 'projects', self.public / 'projects'):
            if not parent.is_dir():
                continue
            for store in parent.iterdir():
                if store.name in keep or not Project.STORE.fullmatch(store.name):
                    continue
                private = self.store_private(store.name)
                private.mkdir(parents=True, exist_ok=True)
                with AtomicFile.locked(private / 'publish.lock', blocking=False) as acquired:
                    if acquired:
                        shutil.rmtree(self.store_public(store.name), ignore_errors=True)
                        shutil.rmtree(private, ignore_errors=True)

    def authorize_receive(self, store: str, alias: str) -> Path:
        """Проверка на хосте перед публикацией: шлюзу и манифесту она не доверяет.

        Вызывается под блокировкой хранилища и заново записывает настройку
        движка из каталога, чтобы публикация шла ровно по действующей настройке.
        """
        for project, _, _, writable in self.entries():
            if project.store == store and project.alias == alias:
                if not writable or self.disabled_flag.exists():
                    raise SettingsRefused('Запись в этот проект сейчас не разрешена.')
                with WriteClaims(self.vm_state).locked():
                    WriteClaims(self.vm_state).check([project])
                return self.materialize(store)
        raise SettingsRefused('Проект недоступен для публикации.')

    def store_of(self, alias: str) -> str:
        return self.find(self.load(), alias).store

    # Отчёты.

    def sync_required(self, project: Project, status: StoreStatus) -> bool:
        return status.view_digest != self.content_digest(project.settings, project.store)

    def listing(self) -> dict[str, object]:
        rows = []
        assigned = {item.store: (item, status, served, writable)
                    for item, status, served, writable in self.entries()}
        for profile in self.load():
            project, status, served, writable = assigned.get(profile.store, (profile, StoreStatus(), False, False))
            assignment = {'dedicated': True, 'assignment': project.alias if served else ''}
            rows.append({**profile.summary(), **(assignment if self.chat_file.exists() else {}),
                         'state': status.state, 'served': served, 'writeOpen': writable,
                         'lastSuccess': status.last_success or None, 'lastAttempt': status.last_attempt or None,
                         'reason': status.reason or None,
                         'replacementCount': ProjectReplacements.count(self.store_private(project.store)),
                         'ca': (self.store_private(project.store) / 'ca.pem').is_file(),
                         'syncRequired': self.sync_required(project, status)})
        return {'limit': self.LIMIT, 'projects': rows}

    REASON_LABELS = {'network': 'upstream временно недоступен', 'timeout': 'upstream не ответил вовремя',
                     'tls': 'сертификат upstream не прошёл проверку', 'denied': 'провайдер подтвердил отказ',
                     'publish': 'ошибка публикации на хосте', 'branch': 'ветка недоступна',
                     'projection': 'проекция не прошла обязательную проверку'}

    def status_text(self, writer_running: bool) -> str:
        labels = {'pending': 'ожидает первой синхронизации', 'ok': 'синхронизирован',
                  'stale': 'upstream недоступен, выдаётся последняя проверенная копия только для чтения',
                  'failed': 'синхронизация не удалась, проверенной копии нет',
                  'revoked': 'доступ отозван провайдером, выдача выключена'}
        lines = [f'Проектов: {len(self.load())} из {self.LIMIT}. Режим: зеркала хоста.']
        for project, status, served, writable in self.entries():
            summary = project.summary()
            target = ('GitLab ' + project.origin if project.provider == 'gitlab' else 'GitHub')
            lines.append(f'{project.alias}: {summary["guestUrl"]}')
            lines.append(f'  Провайдер: {target}; репозиторий: {project.repository}')
            if 'branchRules' in summary:
                rules = summary['branchRules']
                lines.append(f'  База: {summary["baseBranch"]}')
                lines.append('  Чтение: ' + ', '.join(rules.get('read', [])))
                lines.append('  Запись: ' + (', '.join(rules.get('write', [])) or 'нет'))
            elif project.writable:
                lines.append(f'  Ветка записи: {summary["writeBranch"]}')
            else:
                lines.append('  Режим: только чтение')
            if summary['readBranches']:
                lines.append('  Ветки чтения: ' + ','.join(f'{key}={value}'
                                                          for key, value in sorted(summary['readBranches'].items())))
            lines.append(f'  Состояние: {labels[status.state]}')
            if project.settings.get('projectionGate'):
                lines.append('  Проверка проекции обязательна. Для выдачи нужен обработчик хоста.')
                if not writer_running:
                    served = writable = False
            if status.reason and status.state != 'ok':
                lines.append(f'  Причина: {self.REASON_LABELS[status.reason]}')
            if (self.store_private(project.store) / 'ca.pem').is_file():
                lines.append('  TLS: доверенный CA проекта')
            if status.view_digest and self.sync_required(project, status):
                lines.append('  Настройка или правила изменены: выдача выключена до синхронизации.')
            lines.append(f'  Последняя проверенная копия: {status.last_success or "нет"}')
            if status.last_attempt and status.last_attempt != status.last_success:
                lines.append(f'  Последняя попытка: {status.last_attempt}')
            if not served:
                access = 'не выдаётся'
            elif writable and writer_running:
                access = ('чтение и публикация по правилам' if 'branchRules' in summary
                          else 'чтение и публикация в work')
            elif writable:
                access = 'только чтение, обработчик публикации не запущен'
            else:
                access = 'только чтение'
            lines.append(f'  Гостю: {access}')
        return '\n'.join(lines)


class LegacyMigration:
    """Явный и обратимый перенос прежнего /project.git в каталог проектов.

    Перенос сохраняет адрес /project.git и SHA, которые уже видел гость:
    каталог движка вместе с его секретом и опубликованные снимки переезжают
    в хранилище проекта project без пересборки. Все проверки идут до первого
    изменения. Единственная точка переключения для шлюза — атомарная запись
    манифеста; до неё любой сбой возвращает прежнее состояние. Откат делает
    то же в обратную сторону, точкой переключения служит удаление манифеста.

    Порядок блокировок: прежняя блокировка публикации, блокировка хранилища,
    блокировка каталога. Обработчик публикации и синхронизация прежнего
    режима берут ту же прежнюю блокировку и ждут окончания переноса.
    """

    def __init__(self, catalog: ProjectCatalog) -> None:
        self.catalog = catalog
        self.private = catalog.private
        self.public = catalog.public

    @staticmethod
    def heads(repository: Path) -> str:
        result = subprocess.run(
            ['git', '-C', str(repository), 'for-each-ref', '--format=%(objectname) %(refname)', 'refs/heads/'],
            env={'PATH': os.environ.get('PATH', '/usr/bin:/bin'), 'GIT_CONFIG_NOSYSTEM': '1',
                 'GIT_CONFIG_GLOBAL': os.devnull, 'LC_ALL': 'C'},
            capture_output=True, text=True, timeout=60)
        if result.returncode:
            raise SettingsRefused('Опубликованная копия не читается.')
        return result.stdout

    def published_view(self, public: Path) -> str:
        try:
            view = (public / 'current').read_text().strip()
        except OSError:
            raise SettingsRefused('Нет опубликованной копии /project.git. Выполните host-sync и повторите.') from None
        if not ProjectCatalog.VIEW.fullmatch(view) or not (public / view / 'clean.git').is_dir():
            raise SettingsRefused('Указатель опубликованной копии повреждён. Выполните host-sync и повторите.')
        return view

    def check_engine(self, engine: Path, view: Path) -> None:
        """Снимок должен совпадать с тем зеркалом движка, которое выберет
        следующая синхронизация при текущей настройке и точных байтах правил
        фильтрации. Тогда перенос продолжит ту же историю, а изменённые
        правила фильтрации обнаруживаются по содержимому, а не по времени файла."""
        if not (engine / 'secret').is_file():
            raise SettingsRefused('Движок прежнего зеркала не найден. Выполните host-sync и повторите.')
        policy = self.private / 'filter-rules.json'
        environment = {key: value for key, value in os.environ.items() if not key.startswith('GIT_')}
        environment.update(GIT_HOST_DIRECT='1', GIT_MIRROR_ROOT=str(engine),
                           GIT_MIRROR_CONFIG=str(self.catalog.legacy_config),
                           GIT_HOST_CONTENT_POLICY=str(policy) if policy.is_file() else '',
                           PYTHONDONTWRITEBYTECODE='1')
        located = subprocess.run([sys.executable, str(V2 / 'git-mirror.py'), 'host-locate'], env=environment,
                                 capture_output=True, text=True, timeout=120)
        home = located.stdout.strip()
        if located.returncode or not re.fullmatch(r'mirrors/[0-9a-f]{64}', home):
            raise SettingsRefused('Для текущей настройки и правил фильтрации зеркало не построено. '
                                  'Выполните host-sync и повторите перенос.')
        if self.heads(engine / home / 'clean.git') != self.heads(view / 'clean.git'):
            raise SettingsRefused('Опубликованная копия не совпадает с зеркалом движка. '
                                  'Выполните host-sync и повторите перенос.')

    def check_audit(self, view: Path) -> None:
        """Переносится только копия, которая проходит аудит публикации по всем
        веткам и истории с действующими правилами. Отчёт и черновик правил
        пишутся во временный каталог: проверка ничего не меняет в состоянии."""
        with tempfile.TemporaryDirectory() as scratch:
            rules = Path(scratch) / 'audit-rules.json'
            source = self.private / 'audit-rules.json'
            rules.write_bytes(source.read_bytes() if source.is_file() else b'{}\n')
            environment = {**os.environ, 'PYTHONDONTWRITEBYTECODE': '1'}
            result = subprocess.run(
                [sys.executable, str(V2 / 'host' / 'git_audit.py'), str(self.public),
                 str(self.catalog.legacy_config), str(rules), str(Path(scratch) / 'report.json'),
                 '--candidate', str(view / 'clean.git')],
                env=environment, capture_output=True, text=True, timeout=600)
        if result.returncode:
            raise SettingsRefused('Опубликованная копия не проходит аудит публикации. '
                                  'Пересоберите зеркало (vm-git-host-rebuild) и повторите перенос.')

    @staticmethod
    def link_views(source: Path, target: Path, view: str) -> None:
        """Снимок копируется жёсткими ссылками: без пересборки и без смены SHA."""
        shutil.copytree(source / view, target / view, copy_function=os.link, symlinks=True)
        pointer = target / '.current.migrate'
        pointer.write_text(view + '\n')
        os.replace(pointer, target / 'current')

    @staticmethod
    def sync_rules(source: Path, target: Path) -> None:
        for name in ProjectCatalog.RULE_FILES:
            if (source / name).is_file():
                shutil.copy2(source / name, target / name)
            else:
                (target / name).unlink(missing_ok=True)

    def migrate(self) -> Project:
        catalog = self.catalog
        legacy_lock = self.private / 'publish.lock'
        with AtomicFile.locked(legacy_lock):
            # Проверки: до них ничего не меняется.
            if catalog.exists() or catalog.manifest_path.exists():
                raise SettingsRefused('Каталог Git-проектов уже создан: переносить нечего.')
            try:
                settings = json.loads(catalog.legacy_config.read_text())
                MirrorEngine.validate(settings)
            except (OSError, ValueError, SettingsRefused):
                raise SettingsRefused('Прежняя настройка Git не найдена или не читается.') from None
            if (self.private / 'filter-required').is_file() and not (self.private / 'filter-rules.json').is_file():
                raise SettingsRefused('Правила фильтрации удалены. Восстановите их и выполните host-sync.')
            if (self.private / 'switch.journal').exists():
                # Пересборка или её откат оборваны: движок и снимок могут быть
                # разных поколений. Их разбирает manage.sh под этой блокировкой.
                raise SettingsRefused('Незавершённое переключение зеркала. Выполните vm-git-audit или host-sync.')
            view = self.published_view(self.public)
            self.check_engine(self.private / 'engine', self.public / view)
            self.check_audit(self.public / view)
            pointer_time = (self.public / 'current').stat().st_mtime
            project = Project(secrets.token_hex(8), Project.LEGACY_ALIAS, settings)
            catalog.check([project])
            claims = WriteClaims(catalog.vm_state)
            store_private = catalog.store_private(project.store)
            store_public = catalog.store_public(project.store)
            # Блокировка занятости веток держится до точки переключения: другая
            # ВМ не откроет запись в ту же ветку между проверкой и каталогом.
            with claims.locked():
                claims.check([project])
                self.switch(project, settings, view, pointer_time, store_private, store_public)
            # После переключения прежняя публикация и копия токена не нужны:
            # откат восстанавливает их из каталога.
            (self.public / 'current').unlink(missing_ok=True)
            for old in self.public.glob('view-*'):
                shutil.rmtree(old, ignore_errors=True)
            catalog.legacy_config.unlink(missing_ok=True)
            return project

    def switch(self, project: Project, settings: dict[str, object], view: str, pointer_time: float,
               store_private: Path, store_public: Path) -> None:
        """Перенос под прежней блокировкой; сбой до записи манифеста откатывается."""
        catalog = self.catalog
        engine_moved = False
        try:
            store_private.mkdir(parents=True)
            store_public.mkdir(parents=True)
            with AtomicFile.locked(store_private / 'publish.lock'), AtomicFile.locked(catalog.lock_path):
                self.sync_rules(self.private, store_private)
                os.rename(self.private / 'engine', store_private / 'engine')
                engine_moved = True
                self.link_views(self.public, store_public, view)
                now = datetime.fromtimestamp(pointer_time, timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ')
                StoreStatus('ok', catalog.content_digest(settings, project.store), now, now).save(
                    catalog.status_path(project.store))
                catalog.save([project])
                catalog.write_manifest()  # Точка переключения шлюза.
        except BaseException:
            if engine_moved:
                os.rename(store_private / 'engine', self.private / 'engine')
            catalog.manifest_path.unlink(missing_ok=True)
            catalog.path.unlink(missing_ok=True)
            shutil.rmtree(store_public, ignore_errors=True)
            shutil.rmtree(store_private, ignore_errors=True)
            raise

    def rollback(self) -> None:
        catalog = self.catalog
        with AtomicFile.locked(self.private / 'publish.lock'):
            projects = catalog.load()
            if (len(projects) != 1 or projects[0].alias != Project.LEGACY_ALIAS or
                    {'branchRules', 'profile', 'projectionGate'}.intersection(projects[0].settings)):
                raise SettingsRefused('Откат возможен, когда в каталоге остался только проект project '
                                      'без branchRules, profile и projectionGate. Проверьте настройки.')
            project = projects[0]
            if catalog.disabled_flag.exists():
                raise SettingsRefused('Выдача проектов выключена. Включите её синхронизацией и повторите откат.')
            store_private = catalog.store_private(project.store)
            store_public = catalog.store_public(project.store)
            with AtomicFile.locked(store_private / 'publish.lock'):
                served = [row for row in catalog.entries() if row[0].store == project.store and row[2]]
                if not served:
                    raise SettingsRefused('Проект project сейчас не выдаётся. Синхронизируйте его и повторите.')
                view = self.published_view(store_public)
                if (self.private / 'engine').exists() or (self.public / 'current').exists():
                    raise SettingsRefused('В прежнем каталоге уже есть зеркало. Откат остановлен без изменений.')
                if not (store_private / 'engine').is_dir():
                    raise SettingsRefused('Движок проекта не найден.')
                if (store_private / 'switch.journal').exists() or (self.private / 'switch.journal').exists():
                    raise SettingsRefused('Незавершённое переключение зеркала. '
                                          'Выполните vm-git-audit или host-sync и повторите.')
                legacy_written = engine_moved = False
                try:
                    with AtomicFile.locked(catalog.lock_path):
                        catalog.legacy_config.parent.mkdir(parents=True, exist_ok=True)
                        AtomicFile.write_json(catalog.legacy_config, project.settings)
                        legacy_written = True
                        self.sync_rules(store_private, self.private)
                        self.link_views(store_public, self.public, view)
                        os.rename(store_private / 'engine', self.private / 'engine')
                        engine_moved = True
                        catalog.manifest_path.unlink()  # Точка переключения шлюза.
                        catalog.path.unlink()
                except BaseException:
                    if engine_moved:
                        os.rename(self.private / 'engine', store_private / 'engine')
                    (self.public / 'current').unlink(missing_ok=True)
                    shutil.rmtree(self.public / view, ignore_errors=True)
                    if legacy_written:
                        catalog.legacy_config.unlink(missing_ok=True)
                    if catalog.path.exists():
                        catalog.write_manifest()
                    raise
            shutil.rmtree(store_public, ignore_errors=True)
            shutil.rmtree(store_private, ignore_errors=True)
            catalog.disabled_flag.unlink(missing_ok=True)


class ProjectCommand:
    """Разбор аргументов и вывод: ошибки не раскрывают токены и пути движка."""

    def __init__(self, arguments: argparse.Namespace) -> None:
        self.arguments = arguments
        self.catalog = ProjectCatalog(arguments.state)

    @staticmethod
    def parser() -> argparse.ArgumentParser:
        parser = argparse.ArgumentParser(description='Каталог Git-проектов ВМ на хосте.')
        parser.add_argument('--state', type=Path, required=True)
        commands = parser.add_subparsers(dest='command', required=True)
        commands.add_parser('list').add_argument('--writer-running', action='store_true')
        add = commands.add_parser('add')
        add.add_argument('--token-fd', type=int)
        update = commands.add_parser('update')
        update.add_argument('alias')
        update.add_argument('--token-fd', type=int)
        commands.add_parser('remove').add_argument('alias')
        rules = commands.add_parser('rules')
        rules.add_argument('alias')
        rules.add_argument('kind', choices=('filter', 'audit', 'replace'))
        ca = commands.add_parser('ca')
        ca.add_argument('alias')
        ca.add_argument('action', choices=('set', 'clear'))
        commands.add_parser('migrate')
        commands.add_parser('rollback')
        status = commands.add_parser('status')
        status.add_argument('--writer-running', action='store_true')
        stores = commands.add_parser('stores')
        stores.add_argument('--alias')
        materialize = commands.add_parser('materialize')
        materialize.add_argument('store')
        materialize.add_argument('--begin-sync', action='store_true')
        projection = commands.add_parser('projection')
        projection.add_argument('store')
        for field in ('config', 'engine', 'candidate', 'approval'):
            projection.add_argument(field, type=Path)
        projection.add_argument('--verify', action='store_true')
        probe = commands.add_parser('projection-access')
        for field in ('alias', 'generation', 'fingerprint'):
            probe.add_argument(field)
        commands.add_parser('check-rollback').add_argument('store')
        record = commands.add_parser('record')
        record.add_argument('store')
        record.add_argument('outcome', choices=('ok', 'failed', 'revoked'))
        record.add_argument('--config', type=Path)
        record.add_argument('--approval', type=Path)
        record.add_argument('--reason', choices=[reason for reason in StoreStatus.REASONS if reason], default='')
        commands.add_parser('publish')
        commands.add_parser('store-of').add_argument('alias')
        authorize = commands.add_parser('authorize-receive')
        authorize.add_argument('store')
        authorize.add_argument('alias')
        visual = commands.add_parser('visual')
        visual.add_argument('alias')
        visual.add_argument('action', choices=('list', 'approve', 'revoke', 'extract'))
        commands.add_parser('has-writable')
        commands.add_parser('enable')
        commands.add_parser('disable')
        return parser

    @staticmethod
    def read_token(descriptor: int) -> str:
        with os.fdopen(descriptor, 'r', encoding='utf8', closefd=True) as handle:
            token = handle.readline(1024).rstrip('\n')
        if not token:
            raise SettingsRefused('Токен не передан.')
        return token

    @staticmethod
    def read_request() -> dict[str, object]:
        try:
            request = json.loads(sys.stdin.read(65536))
        except ValueError:
            raise SettingsRefused('Ожидается JSON-объект настроек проекта.') from None
        if not isinstance(request, dict):
            raise SettingsRefused('Ожидается JSON-объект настроек проекта.')
        if 'token' in request:
            raise SettingsRefused('Токен передаётся только отдельным дескриптором.')
        return request

    def run(self) -> None:
        arguments, catalog = self.arguments, self.catalog
        command = arguments.command
        if command == 'list':
            print(json.dumps({**catalog.listing(), 'writerRunning': arguments.writer_running}, ensure_ascii=False))
        elif command == 'add':
            token = self.read_token(arguments.token_fd) if arguments.token_fd is not None else None
            project = catalog.add(self.read_request(), token)
            print(json.dumps({'alias': project.alias, 'guestUrl': project.summary()['guestUrl']}))
        elif command == 'update':
            token = self.read_token(arguments.token_fd) if arguments.token_fd is not None else None
            project = catalog.update(arguments.alias, self.read_request(), token)
            print(json.dumps({'alias': project.alias, 'guestUrl': project.summary()['guestUrl']}))
        elif command == 'remove':
            catalog.remove(arguments.alias)
        elif command == 'rules':
            catalog.set_rules(arguments.alias, arguments.kind, sys.stdin.read(1024 * 1024))
        elif command == 'ca':
            catalog.set_ca(arguments.alias, arguments.action,
                           sys.stdin.read(TrustAnchor.LIMIT + 1) if arguments.action == 'set' else '')
        elif command == 'migrate':
            project = LegacyMigration(catalog).migrate()
            print(json.dumps({'alias': project.alias, 'guestUrl': project.summary()['guestUrl']}))
        elif command == 'rollback':
            LegacyMigration(catalog).rollback()
        elif command == 'status':
            print(catalog.status_text(arguments.writer_running))
        elif command == 'stores':
            projects = catalog.active()
            if arguments.alias:
                projects = [catalog.find(projects, arguments.alias)]
            for project in projects:
                print(project.store, project.alias)
        elif command == 'materialize':
            catalog.materialize(arguments.store, arguments.begin_sync)
        elif command == 'projection':
            catalog.projection(arguments.store, arguments.config, arguments.engine, arguments.candidate,
                               arguments.approval, arguments.verify)
        elif command == 'projection-access':
            catalog.projection_access(arguments.alias, arguments.generation, arguments.fingerprint)
        elif command == 'check-rollback':
            if catalog.project_of_store(arguments.store).settings.get('projectionGate'):
                raise SettingsRefused('Старое поколение не проверено. Выполните синхронизацию с проверкой.')
        elif command == 'record':
            catalog.record(arguments.store, arguments.outcome, arguments.config, arguments.reason, arguments.approval)
        elif command == 'publish':
            catalog.publish()
        elif command == 'store-of':
            print(catalog.find(catalog.active(), arguments.alias).store)
        elif command == 'authorize-receive':
            catalog.authorize_receive(arguments.store, arguments.alias)
        elif command == 'visual':
            if arguments.action == 'list':
                print(json.dumps(catalog.visual_list(arguments.alias), ensure_ascii=False, indent=2))
            elif arguments.action == 'extract':
                sys.stdout.buffer.write(catalog.visual_extract(arguments.alias, self.read_request()))
            else:
                catalog.visual_decide(arguments.alias, arguments.action, self.read_request())
        elif command == 'has-writable':
            if not any(project.writable or project.settings.get('projectionGate') for project in catalog.load()):
                raise SettingsRefused('Ни в одном проекте не задана ветка записи.')
        elif command in ('enable', 'disable'):
            catalog.set_delivery(command == 'enable')


if __name__ == '__main__':
    parsed = ProjectCommand.parser().parse_args()
    if not Project.STORE.fullmatch(getattr(parsed, 'store', None) or '0' * 16):
        sys.exit('Некорректный идентификатор хранилища.')
    try:
        ProjectCommand(parsed).run()
    except SettingsRefused as refusal:
        print(refusal, file=sys.stderr)
        sys.exit(1)
    except git_projection.Denied as denial:
        sys.exit(f'Выдача Git запрещена ({denial}).')
    except (OSError, ValueError, KeyError, TypeError, subprocess.SubprocessError):
        print('Не удалось обработать каталог Git-проектов.', file=sys.stderr)
        sys.exit(1)
