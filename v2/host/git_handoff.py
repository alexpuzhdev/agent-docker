import os
import re
import secrets
import subprocess
import sys
import tempfile
from pathlib import Path
from types import ModuleType

from chat_contracts import SnapshotCatalog, SnapshotGit, SnapshotRecord
from git_audit import GitAuditRepository
from git_projects import (
    AtomicFile,
    MirrorEngine,
    ProjectCatalog,
    ProjectReplacements,
    SettingsRefused,
)
from git_projection import Denied, Repository, check_source_modes
from git_snapshot import CatalogPair, PublishedGit


class HandoffProjection:
    def __init__(self, engine: ModuleType) -> None:
        self.engine = engine

    def chain(self, incoming: Path, base: str, tip: str) -> list[str]:
        limit = f'--max-count={self.engine.MAX_COMMITS + 1}'
        lines = self.engine.output(incoming, 'rev-list', '--parents', limit, base + '..' + tip)
        commits = []
        expected = tip
        for line in lines.splitlines():
            commit, parent = line.split()
            if commit != expected:
                raise SettingsRefused('Нарушена цепочка коммитов.')
            commits.append(commit)
            expected = parent
        if expected != base or not 1 <= len(commits) <= self.engine.MAX_COMMITS:
            raise SettingsRefused('Передайте линейную серию коммитов от выбранной ветки.')
        return commits[::-1]

    def project(self, incoming: Path, base: str, tip: str, private: Path, gated: bool = False) -> str:
        engine = self.engine
        commits = self.chain(incoming, base, tip)
        ProjectReplacements.load(private)
        path = private / 'filter-rules.json'
        policy = engine.ContentFilter(engine.ContentPolicy.load(path)) if path.exists() else None
        identity = engine.clean_env(**engine.IDENTITY, GIT_AUTHOR_DATE=engine.SNAPSHOT_DATE,
                                    GIT_COMMITTER_DATE=engine.SNAPSHOT_DATE)
        clean = base
        for commit in commits:
            if gated:
                check_source_modes(Repository(incoming), commit)
            tree = engine.sanitized_tree(commit, policy)
            clean = engine.output(incoming, 'commit-tree', tree, '-p', clean, '-m', 'Изменения проекта', env=identity)
        rules = private / 'audit-rules.json'
        os.environ['GIT_HOST_AUDIT_RULES'] = str(rules) if rules.exists() else ''
        os.environ.pop('GIT_HOST_VISUAL_APPROVALS', None)
        engine.CONFIG = private / 'repository.json'
        engine.HostPush.audit(incoming, base, clean)
        return clean


class HandoffReceiver:
    def __init__(self, target: SnapshotCatalog, source: SnapshotCatalog, git: SnapshotGit,
                 projection: HandoffProjection) -> None:
        self.target = target
        self.source = source
        self.git = git
        self.projection = projection
        self.engine = projection.engine

    def policy(self, record: SnapshotRecord) -> Path:
        origin = record['origin']
        for project, status, served, _ in self.source.entries():
            if (served and status.state == 'ok' and project.store == origin['store']
                    and self.source.fingerprint(project) == origin['profile']):
                return self.source.store_private(project.store)
        raise SettingsRefused('Исходное зеркало недоступно или изменились правила.')

    def receive(self, alias: str, generation: str, old: str, new: str, pack: Path, branch: str) -> None:
        match = re.fullmatch(r'handoff/(main|read-[0-9]{2})', branch)
        if not match or old != self.engine.ZERO or not re.fullmatch('[a-f0-9]{40}', new):
            raise SettingsRefused('Нужна новая ветка обмена от выбранной ветки снимка.')
        with CatalogPair.locked(self.source, self.target):
            snapshots = self.target.snapshots()
            record = snapshots[alias]
            if (record['origin']['vm'] != self.source.vm_state.name or self.target.disabled_flag.exists()
                    or generation != self.target.published_view(record['store']) or not self.target.snapshot_approved(record)):
                raise SettingsRefused('Снимок изменился или снят с выдачи.')
            root = self.target.store_public(record['store'])
            self.engine.CLEAN = root / generation / 'clean.git'
            refs = self.git.heads(self.engine.CLEAN)
            if branch in refs:
                raise SettingsRefused('Результат уже передан.')
            base = refs[match[1]]
            private = self.policy(record)
            self.publish(root, private, pack, refs, base, new, branch, record)
            if record['origin'].get('projectionGate'):
                AtomicFile.write_json(self.target.private / 'snapshots.json', snapshots)
                self.target.write_manifest()

    def publish(self, root: Path, private: Path, pack: Path, refs: dict[str, str], base: str,
                new: str, branch: str, record: SnapshotRecord) -> None:
        engine = self.engine
        incoming = engine.ROOT / 'incoming.git'
        (engine.ROOT / 'tmp').mkdir()
        engine.SOURCE = incoming
        engine.HostPush.import_pack(incoming, pack)
        gated = record['origin'].get('projectionGate', False)
        refs[branch] = self.projection.project(incoming, base, new, private, gated)
        view = 'view-' + secrets.token_hex(5)
        draft = engine.ROOT / view
        draft.mkdir()
        self.git.copy(incoming, draft / 'clean.git', refs)
        if gated:
            gate = self.target.snapshot_gate(record['origin'])
            record['approval'] = gate.inspect(draft / 'clean.git', refs, 'main', record['access'])
        draft.rename(root / view)
        pointer = engine.ROOT / 'current'
        pointer.write_text(view + '\n')
        pointer.replace(root / 'current')


if __name__ == '__main__':
    try:
        folder, project_alias, version, previous, tip, packet, ref = sys.argv[1:]
        catalog = ProjectCatalog(Path(folder))
        parent = catalog.vm_state.parent / catalog.snapshots()[project_alias]['origin']['vm']
        if not parent.is_dir() or parent.is_symlink() or (parent / 'removed').exists():
            raise SettingsRefused('Исходная ВМ недоступна.')
        with tempfile.TemporaryDirectory(dir=catalog.private) as scratch:
            os.environ['GIT_MIRROR_ROOT'] = scratch
            os.environ['GIT_HOST_DIRECT'] = '1'
            mirror = MirrorEngine.module()
            git = PublishedGit(GitAuditRepository)
            receiver = HandoffReceiver(catalog, ProjectCatalog(parent), git, HandoffProjection(mirror))
            try:
                receiver.receive(project_alias, version, previous, tip, Path(packet), ref)
            except mirror.Refused as denied:
                raise SettingsRefused('Коммиты не прошли проверку.') from denied
    except (Denied, SettingsRefused, KeyError, TypeError, ValueError, OSError, subprocess.SubprocessError):
        sys.exit('Ветка не принята локальным зеркалом.')
