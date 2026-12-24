import re
from dataclasses import dataclass
from typing import Any, Protocol, TypedDict
from urllib.parse import quote

from chat_grants import ChatGrants
from git_audit import AuditRules
from git_projects import SettingsRefused
from git_review import ProviderAPI, Review


class CommentView(TypedDict):
    closed: bool
    outdated: bool
    line: int | None
    path: str
    text: str


class ReviewView(TypedDict):
    head: str
    revision: str
    state: str
    conflicts: bool | None
    checks: tuple[str, ...]
    partial: bool
    entries: list[CommentView]


@dataclass(frozen=True)
class Discussion:
    key: str
    resolved: bool
    outdated: bool
    path: str
    line: int | None
    bodies: tuple[str, ...]


@dataclass(frozen=True)
class Snapshot:
    head: str
    state: str
    conflicts: bool | None
    checks: tuple[str, ...]
    discussions: tuple[Discussion, ...]
    partial: bool

    def __post_init__(self) -> None:
        if not re.fullmatch('(?:[a-f0-9]{40}|[a-f0-9]{64})', self.head) or self.state not in Review.STATES:
            raise ValueError
        if self.conflicts is not None and type(self.conflicts) is not bool:
            raise TypeError
        if any(state not in Review.STATES | {'error', 'expected'} for state in self.checks):
            raise ValueError


class Forge(Protocol):
    def publish(self, number: int, thread: str, text: str) -> None: ...
    def read(self, branch: str, base: str, number: int) -> Snapshot: ...


class GitHub(Forge):
    QUERY = """
    query Review($owner:String!, $repo:String!, $number:Int!) {
      repository(owner:$owner, name:$repo) {
        pullRequest(number:$number) {
          state headRefOid headRefName baseRefName mergeable headRepository { nameWithOwner }
          commits(last:1) { nodes { commit { statusCheckRollup { state } } } }
          reviewThreads(first:50) {
            pageInfo { hasNextPage }
            nodes { id isResolved isOutdated path line
              comments(first:10) { pageInfo { hasNextPage } nodes { body } }
            }
          }
        }
      }
    }
    """

    def __init__(self, api: ProviderAPI, repository: str) -> None:
        self.api = api
        self.repository = repository

    @staticmethod
    def thread(item: dict[str, Any]) -> Discussion:
        if type(item['isResolved']) is not bool or type(item['isOutdated']) is not bool:
            raise TypeError
        bodies = tuple(note['body'] for note in item['comments']['nodes'])
        return Discussion(item['id'], item['isResolved'], item['isOutdated'], item['path'], item['line'], bodies)

    def publish(self, number: int, thread: str, text: str) -> None:
        query = """mutation Resolve($thread: ID!) {
          resolveReviewThread(input: {threadId:$thread}) { thread { isResolved } }
        }"""
        variables = {'thread': thread}
        if text:
            query = """mutation Reply($thread: ID!, $body: String!) {
              addPullRequestReviewThreadReply(input: {pullRequestReviewThreadId:$thread, body:$body}) {
                clientMutationId
              }
            }"""
            variables['body'] = text
        response = self.api.request('POST', '/graphql', {'query': query, 'variables': variables})
        if not isinstance(response, dict) or response.get('errors'):
            raise SettingsRefused('Провайдер не подтвердил действие.')

    def read(self, branch: str, base: str, number: int) -> Snapshot:
        owner, repo = self.repository.split('/')
        params = {'owner': owner, 'repo': repo, 'number': number}
        response = self.api.request('POST', '/graphql', {'query': self.QUERY, 'variables': params})
        if not isinstance(response, dict):
            raise TypeError
        pr = response['data']['repository']['pullRequest']
        if (pr['headRefName'] != branch or pr['baseRefName'] != base
                or pr['headRepository']['nameWithOwner'].casefold() != self.repository.casefold()):
            raise SettingsRefused('PR не соответствует выданному проекту и веткам.')
        threads = pr.get('reviewThreads') or {}
        items = threads.get('nodes') or []
        partial = bool(response.get('errors')) or threads.get('pageInfo', {}).get('hasNextPage') is not False
        partial |= not isinstance(threads.get('nodes'), list)
        partial |= any(item['comments']['pageInfo']['hasNextPage'] for item in items)
        commits = (pr.get('commits') or {}).get('nodes') or []
        ci = commits[0]['commit']['statusCheckRollup'] if commits else None
        conflicts = {'MERGEABLE': False, 'CONFLICTING': True}.get(pr.get('mergeable'))
        return Snapshot(pr['headRefOid'], pr['state'].lower(), conflicts,
                        (ci['state'].lower(),) if ci else (), tuple(map(self.thread, items)), partial or not commits)


class GitLab(Forge):
    def __init__(self, api: ProviderAPI, repository: str) -> None:
        self.api = api
        self.prefix = '/api/v4/projects/' + quote(repository, safe='') + '/merge_requests/'

    @staticmethod
    def thread(item: dict[str, Any], head: str) -> Discussion | None:
        notes = [note for note in item['notes'] if note['system'] is False]
        if not notes:
            return None
        first = notes[0]
        position = first.get('position') or {}
        outdated = bool(position) and position.get('head_sha') != head
        return Discussion(item['id'], first.get('resolved') is True, outdated, position.get('new_path', ''),
                          position.get('new_line'), tuple(note['body'] for note in notes))

    def publish(self, number: int, thread: str, text: str) -> None:
        if not re.fullmatch('[a-zA-Z0-9_-]+', thread):
            raise SettingsRefused('Некорректный адрес обсуждения.')
        path = self.prefix + str(number) + '/discussions/' + thread
        if text:
            self.api.request('POST', path + '/notes', {'body': text})
        else:
            self.api.request('PUT', path, {'resolved': True})

    def read(self, branch: str, base: str, number: int) -> Snapshot:
        path = self.prefix + str(number)
        mr = self.api.get(path)
        if not isinstance(mr, dict):
            raise TypeError
        if (mr['source_branch'] != branch or mr['target_branch'] != base
                or not mr['source_project_id'] or mr['source_project_id'] != mr['target_project_id']
                or mr['iid'] != number):
            raise SettingsRefused('MR не соответствует выданному проекту и веткам.')
        head = mr['diff_refs']['head_sha']
        ci = mr.get('head_pipeline')
        checks = (ci['status'],) if ci and ci.get('sha') == head else ()
        items = self.api.get(path + '/discussions', per_page='100')
        if not isinstance(items, list):
            raise TypeError
        notes = tuple(note for item in items if (note := self.thread(item, head)) is not None)
        partial = len(items) >= 100 or mr.get('sha') != head or bool(ci and not checks)
        return Snapshot(head, mr['state'], mr.get('has_conflicts'), checks, notes, partial)


class Projection:
    PRIVATE = re.compile(
        r'://|@|\bwww\.|(?:/home|/root|/Users)/|[0-9a-f]{40}|bearer\s+|(?:token|secret|password|api[-_]?key)\s*[:=]'
        r'|(?:^|\s)(?:author|from|signed-off-by|co-authored-by):'
        r'|(?:github_pat_|gh[pousr]_|glpat-|sk-)[a-z0-9_-]+|-----BEGIN .*KEY|<[^>]+>|!?(?:\[.*?\])\(',
        re.IGNORECASE,
    )

    def __init__(self, rules: AuditRules, names: list[str]) -> None:
        self.rules = rules
        self.names = tuple(name.casefold() for name in names if name != 'main')

    def allowed(self, text: str) -> bool:
        if len(text) > 3000:
            return False
        folded = text.casefold()
        return (text.isprintable() and not self.PRIVATE.search(text) and not self.rules.matches(text)
                and not any(name in folded for name in self.names))

    def entry(self, thread: Discussion) -> CommentView:
        lines = []
        hidden = False
        for body in thread.bodies:
            for line in body.splitlines():
                marker = line.upper()
                if '-----BEGIN ' in marker:
                    hidden = True
                if '-----END ' in marker:
                    hidden = False
                    continue
                if hidden:
                    continue
                value = line.strip()
                if value and not value.startswith('>') and self.allowed(value):
                    lines.append(value)
        line = thread.line if type(thread.line) is int and thread.line > 0 else None
        return {'closed': thread.resolved, 'outdated': thread.outdated, 'line': line,
                'path': thread.path if self.allowed(thread.path) else '', 'text': '\n'.join(lines)[:3000]}

    def public(self, snapshot: Snapshot, grant: str) -> ReviewView:
        items = [self.entry(thread) for thread in snapshot.discussions]
        revision = ChatGrants.digest([grant, snapshot.head, snapshot.state, snapshot.checks, snapshot.conflicts,
                                      [vars(item) for item in snapshot.discussions], snapshot.partial])
        return {'revision': revision, 'head': ChatGrants.digest(snapshot.head), 'state': snapshot.state,
                'conflicts': snapshot.conflicts,
                'checks': snapshot.checks, 'partial': snapshot.partial, 'entries': items}
