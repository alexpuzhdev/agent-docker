"""Права принципалов: какие ВМ и проекты, сколько сессий и доработок.

Файл .v2-state/orchestrator/principals.json (на хосте, в ВМ не монтируется):

    {"principals": {
       "qwen-host": {
         "vms": {"vm-07": {"projects": {"atrice": "/home/agent/atrice"}, "max_sessions": 2}},
         "max_revisions": 1}}}

Проект — имя, видимое модели, и каталог внутри гостя, в котором запускается
новая управляемая сессия. Каталог модель не видит и не выбирает. Всё, что
не перечислено, запрещено: неизвестный принципал не видит ничего.
"""

import contextlib
import fcntl
import json
import os
import posixpath
import re
from dataclasses import dataclass
from pathlib import Path

from .contract import PROJECT, VM_ID, TextPolicy

PRINCIPAL = re.compile(r'^[a-z0-9][a-z0-9@._-]{0,63}$')
FOLDER_LIMIT = 1024
DEFAULT_MAX_SESSIONS = 2
DEFAULT_MAX_REVISIONS = 1


class PolicyError(ValueError):
    pass


@dataclass(frozen=True)
class VmGrant:
    vm: str
    projects: dict
    max_sessions: int


@dataclass(frozen=True)
class Grant:
    principal: str
    vms: dict
    max_revisions: int

    def vm(self, vm):
        return self.vms.get(vm)

    def project_dir(self, vm, project):
        grant = self.vms.get(vm)
        return grant.projects.get(project) if grant else None


class Principals:
    def __init__(self, document):
        self.grants = {}
        principals = document.get('principals') if isinstance(document, dict) else None
        if not isinstance(principals, dict):
            raise PolicyError('нет раздела principals')
        for principal, spec in principals.items():
            if not PRINCIPAL.match(principal):
                raise PolicyError('имя принципала %r не подходит' % principal)
            vms = {}
            for vm, vm_spec in (spec.get('vms') or {}).items():
                if not VM_ID.match(vm):
                    raise PolicyError('ВМ %r не подходит' % vm)
                projects = vm_spec.get('projects') or {}
                for project, folder in projects.items():
                    if not PROJECT.match(project) or not isinstance(folder, str) or not folder.startswith('/'):
                        raise PolicyError('проект %r: имя или каталог не подходят' % project)
                maximum = vm_spec.get('max_sessions', 2)
                if not isinstance(maximum, int) or not 1 <= maximum <= 8:
                    raise PolicyError('max_sessions — от 1 до 8')
                vms[vm] = VmGrant(vm, dict(projects), maximum)
            revisions = spec.get('max_revisions', 1)
            if not isinstance(revisions, int) or not 0 <= revisions <= 3:
                raise PolicyError('max_revisions — от 0 до 3')
            self.grants[principal] = Grant(principal, vms, revisions)

    @classmethod
    def load(cls, path):
        return cls(json.loads(Path(path).read_text(encoding='utf-8')))

    def grant(self, principal):
        return self.grants.get(principal)


class GrantProblem(ValueError):
    pass


class PrincipalsFile:
    """principals.json, перечитываемый при каждом обращении.

    Сервис и исполнитель получают его вместо Principals: проект, разрешённый
    в TUI, действует сразу, без перезапуска. Испорченный файл — никаких прав
    (grant → None) и причина в problem().
    """

    def __init__(self, path):
        self.path = path

    def document(self):
        try:
            with open(self.path, encoding='utf-8') as handle:
                document = json.load(handle)
        except FileNotFoundError:
            return {'principals': {}}
        return document

    def load(self):
        return Principals(self.document())

    def problem(self):
        try:
            self.load()
        except (OSError, ValueError) as error:
            return 'principals.json не прочитан: %s' % error
        return None

    def grant(self, principal):
        """Права принципала. Нечитаемый файл — не «прав нет», а PolicyError:
        исполнитель тогда пропускает шаг, а не проваливает подтверждённые задачи."""
        try:
            return self.load().grant(principal)
        except PolicyError:
            raise
        except (OSError, ValueError) as error:
            raise PolicyError('principals.json не прочитан: %s' % error) from None

    @contextlib.contextmanager
    def locked(self):
        folder = os.path.dirname(self.path)
        os.makedirs(folder, mode=0o700, exist_ok=True)
        descriptor = os.open(self.path + '.lock', os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600)
        try:
            fcntl.flock(descriptor, fcntl.LOCK_EX)
            yield
        finally:
            os.close(descriptor)

    def write(self, document):
        Principals(document)  # та же проверка, что при чтении
        temporary = self.path + '.%d.tmp' % os.getpid()
        descriptor = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600)
        with os.fdopen(descriptor, 'w', encoding='utf-8') as handle:
            json.dump(document, handle, ensure_ascii=False, indent=2, sort_keys=True)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, self.path)

    def grants(self, principal):
        try:
            grant = self.grant(principal)
        except PolicyError:
            return []
        if grant is None:
            return []
        return [{'vm': vm, 'project': project, 'folder': folder, 'max_sessions': vm_grant.max_sessions}
                for vm, vm_grant in sorted(grant.vms.items()) for project, folder in sorted(vm_grant.projects.items())]

    def allow(self, principal, vm, project, folder, max_sessions=None):
        """Разрешить проект в ВМ; остальные принципалы и проекты не меняются."""
        ProjectGrant.check(vm, project, folder)
        with self.locked():
            document = self.document()
            principals = document.setdefault('principals', {})
            spec = principals.setdefault(principal, {'vms': {}, 'max_revisions': DEFAULT_MAX_REVISIONS})
            vm_spec = spec.setdefault('vms', {}).setdefault(vm, {'projects': {}, 'max_sessions': DEFAULT_MAX_SESSIONS})
            vm_spec.setdefault('projects', {})[project] = folder
            if max_sessions is not None:
                vm_spec['max_sessions'] = max_sessions
            self.write(document)

    def revoke(self, principal, vm, project):
        with self.locked():
            document = self.document()
            spec = document.get('principals', {}).get(principal) or {}
            vm_spec = (spec.get('vms') or {}).get(vm)
            if not vm_spec or project not in (vm_spec.get('projects') or {}):
                return False
            del vm_spec['projects'][project]
            if not vm_spec['projects']:
                del spec['vms'][vm]
            self.write(document)
            return True


class ProjectGrant:
    """Правила разрешения проекта в ВМ: проверка значений и имя по каталогу."""

    @staticmethod
    def check(vm, project, folder):
        if not isinstance(vm, str) or not VM_ID.fullmatch(vm):
            raise GrantProblem('ВМ в формате vm-05')
        if not isinstance(project, str) or not PROJECT.fullmatch(project):
            raise GrantProblem('имя проекта: строчные латинские буквы, цифры, «.», «_», «-», до 64 символов')
        if not isinstance(folder, str) or not folder.startswith('/') or len(folder.encode('utf-8')) > FOLDER_LIMIT \
                or posixpath.normpath(folder) != folder or folder == '/' \
                or not TextPolicy.acceptable_instructions(folder) or '\n' in folder or '\t' in folder:
            raise GrantProblem('каталог проекта — абсолютный путь внутри ВМ без «..» и лишних «/», '
                               'например /home/agent/atrice')

    @staticmethod
    def name_from_folder(folder):
        """Имя проекта по каталогу: последний компонент, приведённый к правилу PROJECT."""
        base = posixpath.basename(folder.rstrip('/')).lower()
        cleaned = ''.join(character if character.isascii() and (character.isalnum() or character in '._-') else '-'
                          for character in base).strip('-._')[:64]
        return cleaned if cleaned and PROJECT.fullmatch(cleaned) else None
