import json
import sys
from pathlib import Path
from typing import Any

from chat_contracts import Catalog, Claims
from chat_grants import ChatGrants
from git_projects import (
    AtomicFile,
    ProjectCatalog,
    SettingsRefused,
    WriteClaims,
)


class Assignment:
    def __init__(self, catalog: Catalog, claims: Claims, owner: str, instance: str) -> None:
        self.catalog = catalog
        self.claims = claims
        self.owner = owner
        self.instance = instance

    def initialize(self) -> None:
        catalog = self.catalog
        state = ChatGrants.initial(self.owner, self.instance)
        info = catalog.vm_state.stat()
        state['directory'] = [info.st_dev, info.st_ino]
        if (catalog.exists() or catalog.chat_file.exists() or catalog.legacy_config.exists()
                or (catalog.public / 'current').exists() or catalog.manifest_path.exists()):
            raise SettingsRefused('На ВМ уже был Git. Выберите отдельную чистую ВМ.')
        AtomicFile.write_json(catalog.chat_file, state)
        catalog.save([])
        catalog.write_manifest()

    def current(self) -> dict[str, Any]:
        state = self.catalog.chat()
        if state and state['owner'] != self.owner:
            raise SettingsRefused('ВМ закреплена за другим диалогом. Выберите отдельную ВМ.')
        if state and self.instance and state['instance'] != self.instance:
            raise SettingsRefused('Том ВМ изменился. Нужна чистая ВМ.')
        return state

    def listing(self) -> dict[str, Any]:
        state = self.current()
        if not state:
            return {'dedicated': False}
        active = {item.store for item in self.catalog.active(state=state)}
        served = {item.store for item, _, available, _ in self.catalog.entries() if available}
        projects = []
        for profile in self.catalog.load():
            grant = state['grants'].get(profile.store, {})
            projects.append({**profile.summary(), 'assigned': grant.get('alias', ''),
                             'refs': grant.get('refs', {}), 'read': grant.get('read', []),
                             'writeRefs': grant.get('write', []), 'task': grant.get('task', ''),
                             'active': profile.store in active, 'served': profile.store in served})
        return {'dedicated': True, 'projects': projects}

    def change(self, request: dict[str, Any], revoked: bool, commit: bool) -> dict[str, Any]:
        catalog = self.catalog
        profiles = catalog.load()
        profile = catalog.find(profiles, request['project'])
        state = self.current()
        if not state:
            raise SettingsRefused('Сначала выделите ВМ для этого чата.')
        previous = state['grants'].get(profile.store, {})
        if revoked:
            state['grants'].pop(profile.store, None)
            grant = {}
        else:
            grant = ChatGrants.grant(request, profile.settings, catalog.fingerprint(profile),
                                     state['serial'] + 1, previous)
            if grant != previous:
                state['serial'] += 1
            state['grants'][profile.store] = grant
        preview = {'project': profile.alias, 'repository': profile.repository,
                   'profile': profile.settings.get('profile', ''), 'base': profile.settings.get('baseBranch'),
                   'assigned': grant.get('alias', ''), 'refs': grant.get('refs', {}),
                   'task': grant.get('task', ''), 'writeRefs': grant.get('write', []),
                   'revision': ChatGrants.digest([catalog.chat(), state, catalog.fingerprint(profile)])}
        with self.claims.locked():
            if not revoked:
                self.claims.check(catalog.active(profiles, state))
            if commit:
                self.save(request, preview, state, profile.store)
        return preview

    def save(self, request: dict[str, Any], preview: dict[str, Any], state: dict[str, Any],
             store: str) -> None:
        if request.get('revision') != preview['revision']:
            raise SettingsRefused('Назначение изменилось после просмотра. Повторите выбор.')
        catalog = self.catalog
        AtomicFile.write_json(catalog.manifest_path, {'version': catalog.VERSION, 'projects': {}})
        if state['grants'].get(store) != catalog.chat()['grants'].get(store):
            for name in ('pending.json', 'pending.pack'):
                (catalog.store_private(store) / name).unlink(missing_ok=True)
        AtomicFile.write_json(catalog.chat_file, state)
        catalog.write_manifest()

    def run(self, action: str, request: dict[str, Any]) -> dict[str, Any]:
        with AtomicFile.locked(self.catalog.lock_path):
            if action == 'initialize':
                self.initialize()
            if action in ('preview', 'apply', 'remove', 'revoke'):
                return self.change(request, action in ('remove', 'revoke'), action in ('apply', 'revoke'))
            return self.listing()


if __name__ == '__main__':
    try:
        folder, operation, conversation, volume = sys.argv[1:]
        service = Assignment(ProjectCatalog(Path(folder)), WriteClaims(Path(folder)), conversation, volume)
        result = service.run(operation, json.loads(sys.stdin.buffer.read(65537) or b'{}'))
        print(json.dumps(result, ensure_ascii=False))
    except SettingsRefused as refusal:
        sys.exit(str(refusal))
    except (ValueError, KeyError, TypeError, AttributeError, OSError):
        sys.exit('Не удалось проверить ВМ и ветки. Проверьте профиль, базу, ветку задачи и список прав.')
