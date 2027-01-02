import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
from collections.abc import Callable
from pathlib import Path
from types import ModuleType
from typing import Any, BinaryIO

from chat_contracts import Catalog
from chat_grants import ChatGrants
from git_projects import AtomicFile, MirrorEngine, ProjectCatalog, SettingsRefused


class ChatExchange:
    def __init__(self, catalog: Catalog, store: str, alias: str, engine: ModuleType,
                 receive: Callable[[str, str, Path], None]) -> None:
        self.catalog = catalog
        self.receive = receive
        self.store = store
        self.alias = alias
        self.engine = engine
        self.private = catalog.store_private(store)
        self.pending = self.private / 'pending.json'
        self.pack = self.private / 'pending.pack'

    @staticmethod
    def digest(data: BinaryIO) -> str:
        value = hashlib.sha256()
        for block in iter(lambda: data.read(65536), b''):
            value.update(block)
        return value.hexdigest()

    def verify(self, generation: str, writing: bool) -> dict[str, Any]:
        state = self.catalog.chat()
        if not state or state['instance'] != os.environ['CHAT_VOLUME']:
            raise SettingsRefused('Экземпляр ВМ изменился.')
        if generation != self.catalog.published_view(self.store):
            raise SettingsRefused('Поколение зеркала изменилось.')
        for project, _, served, writable in self.catalog.entries():
            if (served and project.store == self.store and project.alias == self.alias
                    and (not writing or writable)):
                return project.settings
        raise SettingsRefused('Доступ закрыт.')

    def upstream(self, settings: dict[str, Any]) -> dict[str, Any]:
        engine = self.engine
        config = engine.parse_config(settings)
        policy = os.environ.get('GIT_HOST_CONTENT_POLICY')
        key, _ = engine.select(config, engine.ContentPolicy.load(Path(policy)) if policy else None)
        state = engine.saved_state(key)
        if not state:
            raise SettingsRefused('Нет проверенной копии.')
        url, env = engine.remote_env(config)
        requested = ['refs/heads/' + name for name in settings['chatRefs']]
        current = engine.GitCommitGraph.upstream_refs(url, env, requested)
        expected = {'refs/heads/' + name: tip['upstream'] for name, tip in state['branches'].items()}
        if current != expected:
            raise SettingsRefused('Изменились ветки провайдера. Синхронизируйте зеркало.')
        return state['branches']

    def stage(self, settings: dict[str, Any], branches: dict[str, Any], generation: str, old: str,
              new: str, pack: str, target: str) -> None:
        branch = next((name for name in settings['branchRules']['write'] if settings['chatRefs'][name] == target), '')
        if not branch or old != branches.get(branch, {}).get('clean', self.engine.ZERO):
            raise SettingsRefused('Запись для этой ветки запрещена.')
        if not re.fullmatch('[a-f0-9]{40}', new) or new == self.engine.ZERO:
            raise SettingsRefused('Неверная вершина.')
        base = branches.get(branch, branches[settings['baseBranch']])['clean']
        with tempfile.TemporaryDirectory(dir=self.private) as scratch:
            candidate = Path(scratch) / 'candidate.pack'
            shutil.copyfile(pack, candidate)
            diff = self.review(Path(scratch) / 'check.git', candidate, base, new,
                               settings.get('projectionGate', False))
            with candidate.open('rb') as data:
                digest = self.digest(data)
            request = {'generation': generation, 'old': old, 'new': new, 'branch': branch, 'alias': self.alias,
                       'digest': digest, 'diff': diff, 'settings': ChatGrants.digest(settings)}
            if self.pending.exists():
                if json.loads(self.pending.read_text()) == request:
                    return
                raise SettingsRefused('Сначала разберите предыдущий push.')
            os.replace(candidate, self.pack)
            AtomicFile.write_json(self.pending, request)

    def review(self, repo: Path, pack: Path, base: str, new: str, gated: bool = False) -> str:
        engine = self.engine
        engine.HostPush.import_pack(repo, pack)
        engine.git(repo, 'merge-base', '--is-ancestor', base, new)
        revisions = base + '..' + new
        if engine.output(repo, 'rev-list', '--merges', '--max-count=1', revisions):
            raise SettingsRefused('Для проверки нужна линейная история от выбранной ветки.')
        if gated:
            # В pending.json сохраняется сам diff для решения владельца.
            # Проверка должна пройти до формирования этого предпросмотра.
            engine.git(repo, 'update-ref', 'refs/heads/incoming', new)
            engine.HostPush.check_projection(repo, new)
        engine.HostPush.audit(repo, base, new)
        with tempfile.TemporaryFile() as preview:
            subprocess.run(['git', '-C', str(repo), 'log', '--reverse', '-p', '--no-ext-diff',
                            '--no-textconv', '--no-color', '--format=%H%n%B', '--binary', '--full-index',
                            revisions], stdout=preview, stderr=subprocess.DEVNULL,
                           timeout=30, check=True, env=engine.clean_env())
            if preview.tell() > 98304:
                raise SettingsRefused('Слишком большой дифф для предпросмотра.')
            preview.seek(0)
            return preview.read().decode()

    def pending_change(self) -> dict[str, Any]:
        request = json.loads(self.pending.read_text())
        if request['alias'] != self.alias:
            raise SettingsRefused('Изменилось назначение.')
        return request

    def preview(self, detail: str) -> dict[str, Any]:
        if detail in ('baseline', 'solution'):
            return self.solution(detail == 'solution')
        request = self.pending_change()
        return {'branch': request['branch'], 'diff': request['diff'], 'revision': ChatGrants.digest(request),
                'commit': request['new']}

    def solution(self, include_patch: bool) -> dict[str, Any]:
        generation = self.catalog.published_view(self.store)
        if not generation:
            raise SettingsRefused('Нет активного зеркала.')
        settings = self.verify(generation, include_patch)
        tips = self.upstream(settings)
        config = self.engine.parse_config(settings)
        base = settings['baseBranch']
        identity = [config['provider'], config['origin'], config['repository'], base, tips[base]['upstream']]
        clean = tips[base]['clean']
        tree = self.engine.output(self.engine.CLEAN, 'rev-parse', clean + '^{tree}')
        result: dict[str, Any] = {'base': ChatGrants.digest({'source': identity, 'tree': tree}),
                  'profile': ChatGrants.digest(settings), 'generation': generation}
        result['tips'] = {
            settings['chatRefs'][name]: {'source': ChatGrants.digest(tip['upstream']), 'clean': tip['clean']}
            for name, tip in tips.items() if name in settings['chatRefs'] and tip['upstream']
        }
        if include_patch:
            result.update(self.patch(settings, generation, clean))
        return result

    def limited_diff(self, repo: Path, limit: int, *args: str) -> bytes:
        with tempfile.TemporaryFile() as preview:
            subprocess.run(['git', '-C', str(repo), 'diff', '--no-ext-diff', '--no-textconv', '--no-color',
                            '--no-renames', *args, '--'], stdout=preview, stderr=subprocess.DEVNULL,
                           timeout=30, check=True, env=self.engine.clean_env())
            if preview.tell() > limit:
                raise SettingsRefused('Размер изменений превышает предел передачи.')
            preview.seek(0)
            return preview.read(limit)

    def patch(self, settings: dict[str, Any], generation: str, base: str) -> dict[str, Any]:
        request = self.pending_change()
        with self.pack.open('rb') as stream:
            digest = self.digest(stream)
        if (request['settings'] != ChatGrants.digest(settings)
                or request['generation'] != generation or request['digest'] != digest):
            raise SettingsRefused('Пакет или назначение изменилось.')
        new = request['new']
        with tempfile.TemporaryDirectory(dir=self.private) as scratch:
            repo = Path(scratch) / 'solution.git'
            self.engine.HostPush.import_pack(repo, self.pack)
            self.engine.git(repo, 'merge-base', '--is-ancestor', base, new)
            self.engine.HostPush.audit(repo, base, new)
            changes = self.limited_diff(repo, 32768, '--name-only', '-z', base, new)
            files = changes.decode().strip('\0').split('\0')
            if not changes or not all(path.isprintable() for path in files):
                raise SettingsRefused('Не удалось проверить список файлов.')
            patch = self.limited_diff(repo, 98304, base, new)
            if b'Binary files ' in patch:
                raise SettingsRefused('Для проверки нужен текстовый дифф до 96 КиБ.')
            rows = [line for line in patch.decode().split('\n') if not line.startswith('index ')]
            clean = '\n'.join(rows)
            raw = os.environ.get('GIT_HOST_AUDIT_RULES')
            rules = self.engine.AuditRules.load(json.loads(Path(raw).read_text()) if raw else {}, settings)
            exposed = '\n'.join([*files, clean])
            if (rules.strict().matches(exposed)
                    or re.search(r'://|[\w.-]+@[\w.-]+|(?:/home|/root|/Users)/|[0-9a-f]{40}', exposed)
                    or any(name in exposed for name in settings['chatRefs'] if name != 'main')):
                raise SettingsRefused('Дифф содержит закрытые сведения. Передача запрещена.')
            return {'revision': ChatGrants.digest(request), 'files': files, 'diff': clean,
                    'branch': settings['chatRefs'][request['branch']]}

    def decide(self, action: str, token: str, owner: str) -> None:
        if self.catalog.chat().get('owner') != owner:
            raise SettingsRefused('Изменился владелец назначения.')
        if action == 'show':
            print(json.dumps(self.preview(token)))
            return
        request = self.pending_change()
        revision = ChatGrants.digest(request)
        if token != revision:
            raise SettingsRefused('Изменился запрос публикации.')
        if action == 'approve':
            self.publish(request)
        self.pending.unlink()
        self.pack.unlink(missing_ok=True)

    def publish(self, request: dict[str, Any]) -> None:
        settings = self.verify(request['generation'], True)
        if ChatGrants.digest(settings) != request['settings']:
            raise SettingsRefused('Настройки изменились.')
        with self.pack.open('rb') as data:
            if self.digest(data) != request['digest']:
                raise SettingsRefused('Пакет изменился.')
        self.upstream(settings)
        self.catalog.authorize_receive(self.store, self.alias)
        os.environ['GIT_HOST_BRANCH'] = request['branch']
        self.receive(request['old'], request['new'], self.pack)

    def run(self, action: str, args: list[str]) -> None:
        if action in ('show', 'decline', 'approve'):
            self.decide(action, *args)
            return
        settings = self.verify(args[0], action == 'stage')
        branches = self.upstream(settings)
        if action == 'stage':
            self.stage(settings, branches, *args)


if __name__ == '__main__':
    folder, store_id, project_alias, operation, *params = sys.argv[1:]
    catalog = ProjectCatalog(Path(folder))
    mirror = MirrorEngine.module()
    try:
        with AtomicFile.locked(catalog.lock_path):
            publisher = mirror.HostPush(mirror.BranchExport)
            ChatExchange(catalog, store_id, project_alias, mirror, publisher.receive).run(operation, params)
    except SettingsRefused as refusal:
        sys.exit(str(refusal))
    except (OSError, ValueError, TypeError, KeyError, subprocess.SubprocessError, mirror.Refused):
        sys.exit('Не удалось проверить права, состояние ветки или содержимое публикации.')
