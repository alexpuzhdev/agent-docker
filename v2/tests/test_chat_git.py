import http.server
import json
import ssl
import subprocess
import sys
import threading
from pathlib import Path
from typing import Any
from uuid import uuid4

sys.path.insert(0, str(Path(__file__).parent))

from fake_forge import TestAuthority
from test_git_projects import GITHUB_TOKEN, GITLAB_ORIGIN, GITLAB_TOKEN, ProjectsStand
from test_git_review import ReviewEndpoint


class SnapshotEndpoint(ReviewEndpoint):
    def do_POST(self) -> None:
        data = json.loads(self.rfile.read(int(self.headers['Content-Length'])))
        self.server.requests.append(data)
        if data.get('query', '').startswith('mutation'):
            self.server.writes.append(data)
            thread = self.server.thread
            variables = data['variables']
            if 'body' in variables:
                thread['comments']['nodes'].append({'body': variables['body']})
            else:
                thread['isResolved'] = True
            self.close_connection = True
            return
        if self.path.endswith('/notes'):
            self.server.writes.append(data)
            self.server.note.append({'system': False, 'body': data['body']})
            self.close_connection = True
            return
        self.do_GET()

    def do_PUT(self) -> None:
        data = json.loads(self.rfile.read(int(self.headers['Content-Length'])))
        self.server.writes.append(data)
        self.server.note[0]['resolved'] = data['resolved']
        self.close_connection = True


class ChatGitTest(ProjectsStand):
    def setUp(self) -> None:
        super().setUp()
        self.owner = str(uuid4())
        self.action('initialize')
        self.settings('add', request={
            'provider': 'github', 'repository': 'owner/alpha', 'baseBranch': 'main', 'write': True,
            'branchRules': {'write': ['agent/*'], 'read': ['release/*']},
        }, token=GITHUB_TOKEN)

    def action(self, mode: str, owner: str = '', ok: bool = True, instance: str = 'agent-docker-v2-vm-07_guest@sample',
               **body: Any) -> dict[str, Any]:
        command = [sys.executable, str(self.project / 'v2/host/chat_git.py'), str(self.state), mode,
                   owner or self.owner, instance]
        result = subprocess.run(command, check=False, input=json.dumps(body), text=True, capture_output=True,
                                env=self.env)
        self.assertNotIn(GITHUB_TOKEN, result.stdout + result.stderr)
        self.assertEqual(result.returncode == 0, ok, result.stderr)
        return json.loads(result.stdout) if ok else {}

    def assign(self, project: str = 'p1', **params: Any) -> dict[str, Any]:
        preview = self.action('preview', project=project, **params)
        return self.action('apply', revision=preview['revision'], project=project, **params)

    def published(self) -> dict[str, Any]:
        return json.loads((self.public / 'projects.json').read_text())['projects']

    def test_chat_projects(self) -> None:
        self.sync()
        self.assertEqual(self.published(), {})
        self.git('-C', str(self.alpha), 'branch', 'release/private', 'main')
        self.git('-C', str(self.alpha), 'branch', 'agent/hidden', 'main')
        request = {'read': ['release/private'], 'write': ['agent/task', 'agent/new'], 'task': 'agent/task'}
        preview = self.assign(**request)
        self.assertEqual(preview['assigned'], 'repo-01')
        self.assertEqual(preview['refs']['agent/task'], 'work-02')
        self.sync()
        manifest = self.published()
        self.assertEqual(list(manifest), ['repo-01'])
        served = manifest['repo-01']
        self.assertTrue(served['write'])
        self.assertEqual(served['access']['taskBranch'], 'work-02')
        self.assertNotIn('private', json.dumps(manifest))
        self.assertNotIn('agent/', json.dumps(manifest))
        folder = self.public / 'projects' / served['store']
        clean = folder / (folder / 'current').read_text().strip() / 'clean.git'
        self.assertEqual(set(self.heads(clean)), {'refs/heads/main', 'refs/heads/read-01', 'refs/heads/work-02'})
        self.assertEqual(self.assign(**request)['assigned'], 'repo-01')
        self.action('list', owner=str(uuid4()), ok=False)
        self.action('list', instance='volume-b', ok=False)
        self.action('preview', project='p1', write=['main'], ok=False)
        self.action('preview', project='p1', write=['release/private'], ok=False)
        self.action('preview', project='p1', write=['agent/*'], ok=False)
        self.assertEqual(self.published(), manifest)
        self.settings('add', request={'repository': 'owner/beta', 'baseBranch': 'main'}, token=GITHUB_TOKEN)
        self.assign('p2')
        self.assertEqual(self.published(), manifest)
        revision = self.action('remove', project='p1', instance='')['revision']
        self.action('revoke', project='p1', instance='', revision=revision)
        self.assertNotIn('repo-01', self.published())
        self.assertEqual(self.assign(**request)['assigned'], 'repo-03')

    def test_changed_profile_requires_new_grant(self) -> None:
        preview = self.action('preview', project='p1', write=['agent/test'])
        self.settings('update', 'p1', request={'branchRules': {'write': ['agent/other']}})
        self.action('apply', project='p1', write=['agent/test'], revision=preview['revision'], ok=False)
        self.assign(write=['agent/other'])
        self.sync()
        self.assertTrue(self.published())
        self.settings('update', 'p1', request={'branchRules': {'write': ['agent/new']}})
        self.assertFalse(self.published())
        self.assertFalse(self.action('list')['projects'][0]['active'])

    def gateway(self) -> str:
        (self.bin / 'docker').write_text("""#!/bin/bash
if [[ $(ulimit -v) == 1048576 && ${MALLOC_ARENA_MAX:-0} != 2 ]]; then
    echo 'runtime/cgo: pthread_create failed' >&2
    exit 1
fi
case "$*" in
*" ps -q vm") echo vm;;
"inspect "*) echo agent-docker-v2-vm-07_guest;;
"volume inspect "*) echo sample;;
esac
""")
        scratch = self.work / 'gateway'
        scratch.mkdir()
        socket_path = self.start_writer()
        command = """const {createGitHandler} = require(process.argv[1]);
const server = require('node:http').createServer(createGitHandler());
server.listen(0, '127.0.0.1', () => console.log(server.address().port));"""
        process = subprocess.Popen(['node', '-e', command, str(self.project / 'v2/git-gateway.cjs')],
                                   env={**self.env, 'GIT_HOST_PUBLISHED_ROOT': str(self.public),
                                        'GIT_MIRROR_ROOT': str(scratch), 'GIT_HOST_PUBLISH_SOCKET': str(socket_path)},
                                   stdout=subprocess.PIPE, text=True)
        assert process.stdout
        self.addCleanup(process.stdout.close)
        self.addCleanup(process.wait, 10)
        self.addCleanup(process.terminate)
        return 'http://127.0.0.1:' + str(int(process.stdout.readline()))

    def test_gateway_push_requires_approval_and_revocation_blocks_fetch(self) -> None:
        self.assign(write=['agent/task'])
        self.sync()
        url = self.gateway() + '/repo-01.git'
        guest = self.work / 'guest'
        self.git('clone', '--branch', 'work-01', url, str(guest))
        self.assertNotIn('owner/alpha', self.git('-C', str(guest), 'remote', '-v'))
        history = self.git('-C', str(guest), 'log', '--all')
        self.assertNotIn('Ivan Petrov', history)
        self.assertNotIn('Внутреннее сообщение', history)
        self.commit(guest, 'first.txt', 'first')
        self.commit(guest, 'delta.txt', 'added')
        original = self.heads(self.alpha)
        refused = self.at_guest(guest, 'push', 'origin', 'HEAD:main')
        self.assertNotEqual(refused.returncode, 0)
        queued = self.at_guest(guest, 'push', 'origin', 'HEAD:work-01')
        self.assertIn('передан владельцу', queued.stderr)
        self.assertEqual(self.heads(self.alpha), original)
        result = self.manage('vm-chat-git', 'show', self.owner, 'repo-01')
        self.assertEqual(result.returncode, 0, result.stderr)
        change = json.loads(result.stdout)
        reference = self.manage('vm-chat-git', 'show', self.owner, 'repo-01', 'baseline')
        self.assertEqual(reference.returncode, 0, reference.stderr)
        candidate = self.manage('vm-chat-git', 'show', self.owner, 'repo-01', 'solution')
        self.assertEqual(candidate.returncode, 0, candidate.stderr)
        solution = json.loads(candidate.stdout)
        self.assertEqual(solution['base'], json.loads(reference.stdout)['base'])
        self.assertEqual(solution['files'], ['delta.txt', 'first.txt'])
        self.assertEqual(solution['branch'], 'work-01')
        self.assertIn('+added', solution['diff'])
        for hidden in ('agent/task', 'owner/alpha', change['commit'], GITHUB_TOKEN):
            self.assertNotIn(hidden, candidate.stdout)
        other = self.manage('vm-chat-git', 'show', str(uuid4()), 'repo-01', 'solution')
        self.assertNotEqual(other.returncode, 0)
        self.assertIn('+added', change['diff'])
        self.assertIn('+first', change['diff'])
        self.assertEqual(change['branch'], 'agent/task')
        self.assertNotEqual(self.manage('vm-chat-git', 'approve', self.owner, 'repo-01', 'stale').returncode, 0)
        self.assertEqual(self.heads(self.alpha), original)
        result = self.manage('vm-chat-git', 'approve', self.owner, 'repo-01', change['revision'])
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.git('-C', str(self.alpha), 'show', 'agent/task:delta.txt'), 'added')
        self.assertEqual(self.heads(self.alpha)['refs/heads/main'], original['refs/heads/main'])
        self.assertEqual(self.at_guest(guest, 'fetch').returncode, 0)
        updated = self.manage('vm-chat-git', 'show', self.owner, 'repo-01', 'baseline')
        self.assertEqual(updated.returncode, 0, updated.stderr)
        tip = json.loads(updated.stdout)['tips']['work-01']
        self.assertEqual(len(tip['source']), 64)
        self.assertEqual(tip['clean'], self.git('-C', str(guest), 'rev-parse', 'origin/work-01').strip())
        revision = self.action('remove', project='p1', instance='')['revision']
        self.action('revoke', project='p1', revision=revision, instance='')
        self.assertNotEqual(self.at_guest(guest, 'fetch').returncode, 0)
        self.assertEqual((guest / 'delta.txt').read_text(), 'added')

    def at_guest(self, guest: Path, *args: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run(['git', '-C', str(guest), *args], env=self.env,
                              text=True, capture_output=True, timeout=60, check=False)

    def test_one_writer_across_instances_and_offline_release(self) -> None:
        self.assign(write=['agent/task'])
        first, owner = self.state, self.owner
        self.state = self.state_root / 'vm-08'
        self.state.mkdir()
        (self.state / 'resources').write_text('2 1024 8\n')
        (self.state / 'upstream').touch()
        self.owner = str(uuid4())
        self.action('initialize', instance='volume-b')
        for repo in ('owner/alpha', 'owner/beta'):
            result = self.manage('vm-git-projects', 'add', extra={'VM': 'vm-08'}, token=GITHUB_TOKEN,
                                 stdin=json.dumps({'repository': repo, 'baseBranch': 'main', 'write': True,
                                                   'writeBranch': 'agent/task'}))
            self.assertEqual(result.returncode, 0, result.stderr)
        self.action('preview', project='p1', write=['agent/task'], instance='volume-b', ok=False)
        self.action('preview', project='p1', read=['agent/task'], instance='volume-b')
        self.action('preview', project='p2', write=['agent/task'], instance='volume-b')
        second, second_owner = self.state, self.owner
        self.state, self.owner = first, owner
        revision = self.action('remove', project='p1', instance='')['revision']
        self.action('revoke', project='p1', instance='', revision=revision)
        self.state, self.owner = second, second_owner
        preview = self.action('preview', project='p1', write=['agent/task'], instance='volume-b')
        self.action('apply', project='p1', write=['agent/task'], instance='volume-b', revision=preview['revision'])
        self.assertTrue(self.action('list', instance='volume-b')['projects'][0]['active'])

    def forge_server(self) -> http.server.ThreadingHTTPServer:
        authority = TestAuthority(self.work / 'ca', 'review')
        server = http.server.ThreadingHTTPServer(('127.0.0.1', 0), SnapshotEndpoint)
        self.addCleanup(server.server_close)
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        context.load_cert_chain(authority.cert_path, authority.key_path)
        server.socket = context.wrap_socket(server.socket, server_side=True)
        server.calls = []
        server.requests = []
        server.writes = []
        server.code = 200
        server.responses = {}
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.shutdown)
        script = self.project / 'v2/host/git_review.py'
        script.write_text(script.read_text().replace(
            "'https://api.github.com' if self.github else project.origin",
            repr(f'https://localhost:{server.server_port}')))
        self.settings('add', request={
            'provider': 'gitlab', 'origin': GITLAB_ORIGIN, 'repository': 'group/sub/beta',
            'baseBranch': 'main', 'write': True, 'branchRules': {'write': ['agent/*']},
        }, token=GITLAB_TOKEN)
        for profile in ('p1', 'p2'):
            self.set_ca(profile, authority.ca_pem)
            self.assign(profile, write=['agent/task'])
        self.sync()
        self.gateway()
        return server

    def test_discussion_preview(self) -> None:
        server = self.forge_server()
        page = {'hasNextPage': False}
        body = '> secret-quote\nПроверить пустой ответ\nhttps://sample.invalid/a\nTOKEN=fixture\n' + GITHUB_TOKEN
        body += '\n-----BEGIN PRIVATE KEY-----\nSYNTHETIC-KEY-BODY\n-----END PRIVATE KEY-----'
        body += '\n-----BEGIN OPENSSH PRIVATE KEY-----\nSYNTHETIC-UNTERMINATED'
        thread = {'id': 'private-id', 'isResolved': False, 'isOutdated': False, 'path': 'a.go', 'line': 10,
                  'comments': {'pageInfo': page, 'nodes': [{'body': body, 'author': {'login': 'person'}}]}}
        pr = {'state': 'OPEN', 'headRefOid': 'a' * 40, 'headRefName': 'agent/task', 'baseRefName': 'main',
              'headRepository': {'nameWithOwner': 'owner/alpha'}, 'mergeable': 'CONFLICTING',
              'commits': {'nodes': [{'commit': {'statusCheckRollup': {'state': 'FAILURE'}}}]},
              'reviewThreads': {'pageInfo': page, 'nodes': [thread, {**thread, 'isResolved': True}]}}
        server.responses['/graphql'] = {'data': {'repository': {'pullRequest': pr}}}
        args = ('vm-chat-review', self.owner, 'repo-01', 'work-01', '7')
        result = self.manage(*args)
        self.assertEqual(result.returncode, 0, result.stderr)
        view = json.loads(result.stdout)
        self.assertTrue(view['conflicts'])
        mirror = self.manage('vm-chat-git', 'show', self.owner, 'repo-01', 'baseline')
        self.assertEqual(mirror.returncode, 0, mirror.stderr)
        expected = json.loads(mirror.stdout)['tips']['work-01']['source']
        self.assertNotEqual(view['head'], expected)
        pr['headRefOid'] = self.heads(self.alpha)['refs/heads/agent/task']
        self.assertEqual(json.loads(self.manage(*args).stdout)['head'], expected)
        self.assertEqual(len(view['head']), 64)
        self.assertFalse(view['partial'])
        self.assertTrue(view['entries'][1]['closed'])
        self.assertEqual(view['entries'][0]['text'], 'Проверить пустой ответ')
        for secret in ('private-id', 'person', 'owner/alpha', 'agent/task', GITHUB_TOKEN, 'fixture', 'secret-quote'):
            self.assertNotIn(secret, result.stdout)
        self.assertEqual(server.requests[0]['variables']['number'], 7)
        page['hasNextPage'] = True
        self.assertTrue(json.loads(self.manage(*args).stdout)['partial'])
        pr['headRefName'] = 'another'
        self.assertNotEqual(self.manage(*args).returncode, 0)
        server.code = 403
        self.assertIn('403', self.manage(*args).stderr)
        server.code = 200
        path = '/api/v4/projects/group%2Fsub%2Fbeta/merge_requests/8'
        server.responses[path] = {
            'iid': 8, 'source_branch': 'agent/task', 'target_branch': 'main', 'source_project_id': 1,
            'target_project_id': 1, 'state': 'opened', 'has_conflicts': False,
            'sha': 'b' * 40, 'diff_refs': {'head_sha': 'b' * 40},
            'head_pipeline': {'sha': 'b' * 40, 'status': 'failed', 'trace': 'raw-log'},
        }
        note = {'system': False, 'body': body, 'position': {'head_sha': 'a' * 40, 'new_path': 'a.go'}}
        server.responses[path + '/discussions'] = [{'id': 'd', 'notes': [note, {'system': True, 'body': 'private'}]}]
        result = self.manage('vm-chat-review', self.owner, 'repo-02', 'work-01', '8')
        self.assertEqual(result.returncode, 0, result.stderr)
        view = json.loads(result.stdout)
        self.assertEqual(view['checks'], ['failed'])
        self.assertTrue(view['entries'][0]['outdated'])
        self.assertNotIn('private', result.stdout)
        self.assertNotIn('raw-log', result.stdout)

    def test_confirm_publication_after_lost_reply(self) -> None:
        server = self.forge_server()
        page = {'hasNextPage': False}
        server.thread = {'id': 'thread', 'isResolved': False, 'isOutdated': False, 'path': 'a.go', 'line': 10,
                         'comments': {'pageInfo': page, 'nodes': [{'body': 'Проверить минимум'}]}}
        pr = {'state': 'OPEN', 'headRefOid': 'a' * 40, 'headRefName': 'agent/task', 'baseRefName': 'main',
              'headRepository': {'nameWithOwner': 'owner/alpha'}, 'mergeable': 'MERGEABLE',
              'commits': {'nodes': [{'commit': {'statusCheckRollup': {'state': 'SUCCESS'}}}]},
              'reviewThreads': {'pageInfo': page, 'nodes': [server.thread]}}
        server.responses['/graphql'] = {'data': {'repository': {'pullRequest': pr}}}
        path = '/api/v4/projects/group%2Fsub%2Fbeta/merge_requests/8'
        server.responses[path] = {
            'iid': 8, 'source_branch': 'agent/task', 'target_branch': 'main', 'source_project_id': 1,
            'target_project_id': 1, 'state': 'opened', 'has_conflicts': False,
            'sha': 'b' * 40, 'diff_refs': {'head_sha': 'b' * 40},
        }
        server.note = [{'system': False, 'body': 'Проверить максимум', 'resolved': False}]
        server.responses[path + '/discussions'] = [{'id': 'd', 'notes': server.note}]
        for i, number in enumerate(('7', '8'), start=1):
            args = ('vm-chat-review', self.owner, f'repo-{i:02}', 'work-01', number)
            with subprocess.Popen(['bash', str(self.project / 'v2/manage.sh'), *args], env={**self.env, 'VM': self.VM},
                                  stdin=subprocess.PIPE, stdout=subprocess.PIPE) as status:
                self.assertEqual(status.wait(timeout=4), 0)
                assert status.stdout
                view = json.loads(status.stdout.read())
            request = {'index': 1, 'revision': view['revision'], 'text': 'Проверено тестом', 'resolve': False}
            if number == '7':
                pr['headRefOid'] = 'c' * 40
                self.assertNotEqual(self.manage(*args, 'publish', stdin=json.dumps(request)).returncode, 0)
                pr['headRefOid'] = 'a' * 40
                server.thread['comments']['nodes'][0]['body'] = 'Правка'
                self.assertNotEqual(self.manage(*args, 'publish', stdin=json.dumps(request)).returncode, 0)
                server.thread['comments']['nodes'][0]['body'] = 'Проверить минимум'
                self.assertEqual(len(server.writes), 0)
            sent = self.manage(*args, 'publish', stdin=json.dumps(request))
            self.assertEqual(sent.returncode, 0, sent.stderr)
            self.assertIn('Ответ найден', sent.stdout)
            self.assertNotEqual(self.manage(*args, 'publish', stdin=json.dumps(request)).returncode, 0)
            updated = json.loads(self.manage(*args).stdout)
            self.assertFalse(updated['entries'][0]['closed'])
            request.update(revision=updated['revision'])
            self.assertEqual(self.manage(*args, 'publish', stdin=json.dumps(request)).returncode, 0)
            self.assertEqual(len(server.writes), 2 * i - 1)
            request.update(resolve=True, text='')
            closed = self.manage(*args, 'publish', stdin=json.dumps(request))
            self.assertEqual(closed.returncode, 0, closed.stderr)
            self.assertTrue(json.loads(self.manage(*args).stdout)['entries'][0]['closed'])
            self.assertEqual(len(server.writes), 2 * i)
