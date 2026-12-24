import http.client
import json
import sys
from pathlib import Path

from chat_git import Assignment
from chat_grants import ChatGrants
from forge_actions import Publication, SnapshotReader
from forge_snapshot import Forge, GitHub, GitLab, Projection, ReviewView, Snapshot
from git_audit import AuditRules
from git_projects import AtomicFile, ProjectCatalog, SettingsRefused, WriteClaims
from git_review import HTTPSProvider


class ReviewSession(SnapshotReader):
    def __init__(self, source: Forge, projection: Projection, branch: str, base: str,
                 number: int, grant: str) -> None:
        self.source = source
        self.projection = projection
        self.branch = branch
        self.base = base
        self.number = number
        self.grant = grant

    def snapshot(self) -> Snapshot:
        if not 0 < self.number < 2 ** 31:
            raise SettingsRefused('Проверьте номер PR или MR.')
        return self.source.read(self.branch, self.base, self.number)

    def preview(self) -> ReviewView:
        return self.projection.public(self.snapshot(), self.grant)


if __name__ == '__main__':
    try:
        folder, volume, owner, alias, short, identifier, *command = sys.argv[1:]
        if command and command != ['publish']:
            raise SettingsRefused('Неизвестная команда.')
        raw = sys.stdin.buffer.read(16385) if command else b""
        catalog = ProjectCatalog(Path(folder))
        with AtomicFile.locked(catalog.lock_path):
            state = Assignment(catalog, WriteClaims(Path(folder)), owner, volume).current()
            if not volume or not state:
                raise SettingsRefused('Проверьте назначение чата и ВМ.')
            projects = [item for item, _, served, _ in catalog.entries() if served]
            project = catalog.find(projects, alias)
            grant = state['grants'][project.store]
            aliases = grant['refs']
            branch = next((name for name, value in aliases.items() if value == short), '')
            if not branch or short == 'main':
                raise SettingsRefused('Выберите выданную ветку изменений.')
            base = str(project.settings['baseBranch'])
            private = catalog.store_private(project.store)
            audit = private / 'audit-rules.json'
            rules = AuditRules.load(json.loads(audit.read_text()) if audit.is_file() else {}, project.settings)
            provider = HTTPSProvider(project, private)
            reader: Forge = (GitHub if provider.github else GitLab)(provider, project.repository)
            binding = ChatGrants.digest([owner, volume, grant, branch, identifier])
            session = ReviewSession(reader, Projection(rules.strict(), list(aliases)), branch, base,
                                    int(identifier), binding)
            if command:
                if len(raw) > 16384 or branch not in grant['write']:
                    raise SettingsRefused('Проверьте размер запроса и право записи.')
                request = json.loads(raw)
                publication = Publication(reader, session, session.projection, private / 'review-journal',
                                          int(identifier), binding)
                notice = publication.execute(request['revision'], request['index'], request['text'], request['resolve'])
                print(json.dumps({'notice': notice}, ensure_ascii=False))
            else:
                print(json.dumps(session.preview(), ensure_ascii=False))
    except SettingsRefused as refusal:
        sys.exit(str(refusal))
    except (OSError, ValueError, TypeError, KeyError, AttributeError, IndexError, http.client.HTTPException):
        sys.exit('Не удалось проверить обсуждения и CI. Проверьте номер, права и состояние провайдера.')
