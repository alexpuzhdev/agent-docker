import json
import os
import re
import secrets
import subprocess
import sys
import tempfile
from collections.abc import Callable, Iterator
from contextlib import ExitStack, contextmanager
from pathlib import Path
from typing import Any

from chat_contracts import SnapshotCatalog, SnapshotGit, SnapshotOrigin, SnapshotRecord
from chat_grants import ChatGrants
from git_audit import GitAuditRepository
from git_projection import Denied
from git_projects import AtomicFile, ProjectCatalog, SettingsRefused


class CatalogPair:
    @staticmethod
    @contextmanager
    def locked(source: SnapshotCatalog, target: SnapshotCatalog) -> Iterator[None]:
        with ExitStack() as locks:
            for path in sorted({source.lock_path, target.lock_path}):
                locks.enter_context(AtomicFile.locked(path))
            yield


class PublishedGit(SnapshotGit):
    def __init__(self, repository: Callable[[Path, dict[str, str]], GitAuditRepository]) -> None:
        self.repository = repository
        self.env = {'PATH': os.environ['PATH'], 'GIT_CONFIG_GLOBAL': os.devnull, 'GIT_CONFIG_NOSYSTEM': '1',
                    'GIT_ALLOW_PROTOCOL': 'file', 'GIT_NO_REPLACE_OBJECTS': '1'}

    def heads(self, path: Path) -> dict[str, str]:
        return self.repository(path, self.env).heads()

    def copy(self, source: Path, destination: Path, refs: dict[str, str]) -> None:
        destination.mkdir()
        repository = self.repository(destination, self.env)
        repository.output('init', '--bare', '--template=', '--initial-branch=main')
        specs = [f'{oid}:refs/heads/{name}' for name, oid in refs.items()]
        repository.output('fetch', '--atomic', '--no-tags', '--no-write-fetch-head', str(source), *specs)
        if self.heads(destination) != refs:
            raise SettingsRefused('Снимок не совпадает с выбранными ветками.')


class SnapshotTransfer:
    def __init__(self, source: SnapshotCatalog, target: SnapshotCatalog, git: SnapshotGit) -> None:
        self.source = source
        self.target = target
        self.git = git

    def published(self) -> dict[str, tuple[Path, str, SnapshotOrigin]]:
        result = {}
        for project, status, served, _ in self.source.entries():
            view = self.source.published_view(project.store)
            if served and view and status.state == 'ok':
                path = self.source.store_public(project.store) / view / 'clean.git'
                origin = SnapshotOrigin(vm=self.source.vm_state.name, store=project.store,
                                        profile=self.source.fingerprint(project))
                if project.settings.get('projectionGate'):
                    origin['projectionGate'] = True
                result[project.alias] = path, str(project.guest_access()['base']), origin
        for alias, item in self.source.snapshots().items():
            view = self.source.published_view(item['store'])
            if view and not self.source.disabled_flag.exists() and self.source.snapshot_approved(item):
                result[alias] = self.source.store_public(item['store']) / view / 'clean.git', 'main', item['origin']
        return result

    def listing(self, request: dict[str, Any]) -> dict[str, Any]:
        projects = []
        for alias, (path, base, _) in self.published().items():
            branches = sorted(self.git.heads(path).keys() - {base})
            projects.append({'project': alias, 'base': base, 'branches': branches})
        return {'projects': projects, 'snapshots': sorted(self.target.snapshots())}

    def selection(self, request: dict[str, Any]) -> tuple[Path, dict[str, str], str, SnapshotOrigin]:
        location = self.published().get(request['project'])
        if not location:
            raise SettingsRefused('Сначала синхронизируйте проект и проверьте доступ к зеркалу.')
        path, base, origin = location
        heads = self.git.heads(path)
        grant = ChatGrants.grant({'read': request['branches']}, {'baseBranch': base}, '', 1, {})
        names = grant['refs']
        if not names.keys() <= heads.keys():
            raise SettingsRefused('Выберите ветки из зеркала.')
        refs = {alias: heads[name] for name, alias in names.items()}
        info = self.target.vm_state.stat()
        revision = ChatGrants.digest([str(path), request['project'], names, refs, origin, info.st_dev, info.st_ino])
        return path, refs, revision, origin

    def preview(self, request: dict[str, Any]) -> dict[str, Any]:
        _, refs, revision, _ = self.selection(request)
        return {'revision': revision, 'refs': refs}

    def save(self, snapshots: dict[str, SnapshotRecord]) -> None:
        AtomicFile.write_json(self.target.private / 'snapshots.json', snapshots)
        self.target.write_manifest()

    def drop(self, request: dict[str, Any]) -> dict[str, Any]:
        snapshots = self.target.snapshots()
        del snapshots[request['alias']]
        self.save(snapshots)
        return {}

    def share(self, request: dict[str, Any]) -> dict[str, Any]:
        path, refs, revision, origin = self.selection(request)
        if revision != request['revision']:
            raise SettingsRefused('Зеркало или получатель изменились. Повторите выбор.')
        alias = 'snap-' + revision[:16]
        snapshots = self.target.snapshots()
        if self.target.disabled_flag.exists():
            raise SettingsRefused('Выдача Git отключена. Проверьте настройки ВМ.')
        if alias not in snapshots:
            if any(project.alias == alias for project in self.target.load()):
                raise SettingsRefused('Алиас снимка уже занят проектом.')
            snapshots[alias] = self.install(path, refs, request, origin)
        self.save(snapshots)
        return {'alias': alias, 'refs': refs}

    def install(self, path: Path, refs: dict[str, str], request: dict[str, Any],
                origin: SnapshotOrigin) -> SnapshotRecord:
        target = self.target
        profiles = target.load()
        if len(profiles) + len(target.snapshots()) >= target.LIMIT:
            raise SettingsRefused('Каталог заполнен. Снимите ненужный снимок через /git.')
        if not target.exists() and (target.legacy_config.exists() or (target.public / 'current').exists()):
            raise SettingsRefused('Перенесите прежнее зеркало в каталог через настройки Git.')
        store = secrets.token_hex(8)
        generation = 'view-' + secrets.token_hex(5)
        reads = sorted(refs.keys() - {'main'})
        grant = ChatGrants.grant({'read': reads}, {'baseBranch': 'main'}, '', 1, {})
        access = ChatGrants.access(ChatGrants.settings({}, grant))
        access['write'] = ['handoff/*']
        record = SnapshotRecord(store=store, origin=origin, access=access)
        with tempfile.TemporaryDirectory(dir=target.private) as scratch:
            draft = Path(scratch)
            view = draft / generation
            view.mkdir()
            self.git.copy(path, view / 'clean.git', refs)
            if origin.get('projectionGate'):
                gate = target.snapshot_gate(origin)
                record['approval'] = gate.inspect(view / 'clean.git', refs, 'main', access)
            if self.selection(request)[2] != request['revision']:
                raise SettingsRefused('Ветки изменились при копировании. Повторите выбор.')
            if not target.exists():
                target.save([])
            folder = target.store_public(store)
            folder.mkdir(parents=True)
            view.rename(folder / generation)
            (folder / 'current').write_text(generation + '\n')
        return record

    def run(self, action: str, request: dict[str, Any]) -> dict[str, Any]:
        handlers = {'list': self.listing, 'preview': self.preview, 'share': self.share, 'drop': self.drop}
        with CatalogPair.locked(self.source, self.target):
            return handlers[action](request)


if __name__ == '__main__':
    try:
        folder, operation = sys.argv[1:]
        destination = Path(folder)
        payload = json.loads(sys.stdin.buffer.read(65537))
        name = payload.get('source', destination.name)
        origin = destination.parent / name
        if (not re.fullmatch(r'vm-[0-9]{2,3}', name) or not origin.is_dir() or origin.is_symlink()
                or destination.is_symlink() or (origin / 'removed').exists()):
            raise SettingsRefused('Проверьте выбранную ВМ.')
        git = PublishedGit(GitAuditRepository)
        service = SnapshotTransfer(ProjectCatalog(origin), ProjectCatalog(destination), git)
        print(json.dumps(service.run(operation, payload), ensure_ascii=False))
    except SettingsRefused as refusal:
        sys.exit(str(refusal))
    except (Denied, ValueError, KeyError, TypeError, AttributeError, OSError, subprocess.SubprocessError):
        sys.exit('Не удалось проверить или передать снимок Git.')
