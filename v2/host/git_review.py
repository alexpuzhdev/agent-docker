import http.client
import json
import ssl
import sys
from contextlib import closing
from pathlib import Path
from typing import Protocol
from urllib.parse import quote, urlencode, urlsplit

from git_projects import MirrorEngine, Project, ProjectCatalog, SettingsRefused


class ProviderAPI(Protocol):
    def get(self, path: str, **params: str) -> object: ...
    def request(self, method: str, path: str, payload: dict[str, object] | None = None) -> object: ...


class HTTPSProvider(ProviderAPI):
    LIMIT = 2 * 1024 * 1024

    def __init__(self, project: Project, private: Path) -> None:
        self.project = project
        self.github = project.provider == 'github'
        self.origin = 'https://api.github.com' if self.github else project.origin
        self.ca = private / 'ca.pem'

    def get(self, path: str, **params: str) -> object:
        return self.request('GET', path + '?' + urlencode({'per_page': 1, **params}))

    def request(self, method: str, path: str, payload: dict[str, object] | None = None) -> object:
        origin = urlsplit(self.origin)
        context = ssl.create_default_context(cafile=str(self.ca) if self.ca.is_file() else None)
        token = str(self.project.settings['token'])
        auth = {'Authorization': f'Bearer {token}'} if self.github else {'PRIVATE-TOKEN': token}
        data = json.dumps(payload).encode() if payload is not None else None
        headers = {**auth, 'Accept': 'application/json', 'User-Agent': 'Atrice'}
        if data is not None:
            headers['Content-Type'] = 'application/json'
        with closing(http.client.HTTPSConnection(origin.netloc, timeout=8, context=context)) as client:
            client.request(method, origin.path + path, body=data, headers=headers)
            reply = client.getresponse()
            if reply.status != 200 and not (method == 'POST' and reply.status == 201):
                raise SettingsRefused(f'API вернул HTTP {reply.status}. Проверьте права профиля и сервер.')
            body = reply.read(self.LIMIT + 1)
        if len(body) > self.LIMIT:
            raise SettingsRefused('Слишком большой ответ API.')
        return json.loads(body)


class Review:
    STATES = frozenset({
        'open', 'opened', 'closed', 'merged', 'locked', 'completed', 'queued', 'in_progress', 'requested',
        'waiting', 'pending', 'neutral', 'action_required', 'cancelled', 'failure', 'timed_out', 'stale',
        'success', 'skipped', 'created', 'preparing', 'running', 'failed', 'canceled', 'manual', 'scheduled',
        'waiting_for_resource', 'startup_failure',
    })

    def __init__(self, project: Project, api: ProviderAPI) -> None:
        self.project = project
        self.api = api

    def resolve(self, branch: str) -> str:
        config = MirrorEngine.module().parse_config(self.project.settings)
        rules = config['rules']
        if rules and (branch == config['baseBranch'] or rules.allows(branch, writing=False)):
            return branch
        aliases = {**config['readBranches'], 'main': config['baseBranch'], 'work': config['branch']}
        if not rules and aliases.get(branch):
            return str(aliases[branch])
        raise SettingsRefused('Укажите доступную ветку проекта. Для прежнего режима нужна явно заданная ветка.')

    @classmethod
    def describe(cls, items: object, key: str, state: str) -> str:
        if items == []:
            return 'нет'
        if not isinstance(items, list) or not isinstance(items[0], dict):
            raise TypeError
        item = items[0]
        number = item[key]
        status = item.get('conclusion') if state == 'status' else None
        status = status or item[state]
        if type(number) is not int or number < 1 or status not in cls.STATES:
            raise ValueError
        return f'#{number} {status}'

    def status(self, name: str) -> str:
        branch = self.resolve(name)
        repo = self.project.repository
        if self.project.provider == 'github':
            prefix = f'/repos/{repo}'
            changes = self.api.get(prefix + '/pulls', head=f"{repo.split('/')[0]}:{branch}", state='open')
            runs = self.api.get(prefix + '/actions/runs', branch=branch)
            if not isinstance(runs, dict):
                raise ValueError
            review = 'PR ' + self.describe(changes, 'number', 'state')
            ci = self.describe(runs['workflow_runs'], 'id', 'status')
        else:
            prefix = '/api/v4/projects/' + quote(repo, safe='')
            changes = self.api.get(prefix + '/merge_requests', source_branch=branch, state='opened', scope='all')
            pipelines = self.api.get(prefix + '/pipelines', ref=branch)
            review = 'MR ' + self.describe(changes, 'iid', 'state')
            ci = self.describe(pipelines, 'id', 'status')
        return f'{self.project.alias} / {name}   {review}   CI {ci}'


if __name__ == '__main__':
    try:
        catalog = ProjectCatalog(Path(sys.argv[1]))
        target = catalog.find(catalog.load(), sys.argv[2])
        provider = HTTPSProvider(target, catalog.store_private(target.store))
        print(Review(target, provider).status(sys.argv[3]))
    except SettingsRefused as refusal:
        sys.exit(str(refusal))
    except (OSError, ValueError, TypeError, KeyError, IndexError, http.client.HTTPException):
        sys.exit('Не удалось получить статус PR, MR и CI. Проверьте TLS, подключение и доступ к API.')
