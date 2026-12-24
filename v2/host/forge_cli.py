import http.client
import json
import sys
from pathlib import Path

from chat_git import Assignment
from chat_grants import ChatGrants
from forge_snapshot import Forge, GitHub, GitLab, Projection, ReviewView, Snapshot
from git_audit import AuditRules
from git_projects import AtomicFile, ProjectCatalog, SettingsRefused, WriteClaims
from git_review import HTTPSProvider


class ReviewSession:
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
        folder, volume, owner, alias, short, identifier = sys.argv[1:]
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
            print(json.dumps(session.preview(), ensure_ascii=False))
    except SettingsRefused as refusal:
        sys.exit(str(refusal))
    except (OSError, ValueError, TypeError, KeyError, AttributeError, IndexError, http.client.HTTPException):
        sys.exit('Не удалось проверить обсуждения и CI. Проверьте номер, права и состояние провайдера.')
