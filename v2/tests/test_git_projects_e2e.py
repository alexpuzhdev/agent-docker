"""Сквозной сценарий многопроектного Git-шлюза: четыре синтетических проекта.

Гость работает только через настоящий шлюз (v2/git-gateway.cjs по HTTP) и
настоящий обработчик публикации хоста (vm-git-host-writer). Upstream —
подставные HTTPS-форжи с частным CA и токенами на каждый репозиторий. Живое
состояние, реальные URL и токены не используются.

Матрица: выдача четырёх алиасов одновременно; ветка чтения base = master у
двух проектов и релизную ветку у двух; смена base с master на релизную и
обновления после синхронизации; clone/fetch; отсутствие синтетических
маркеров хоста Git, URL и авторов в refs, коммитах, старых версиях файлов и
ответах шлюза; аудит; запрещённые refs; отказ одного upstream; push в ветку
записи каждого проекта и отказы в master, release, ветку другого проекта,
чужой и несуществующий алиас, удаление ветки и теги.

E2E_MATRIX=<файл> сохраняет матрицу результатов в JSON.
"""

import json
import os
import shutil
import signal
import subprocess
import sys
import time
import unittest
import urllib.error
import urllib.request
from dataclasses import dataclass
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import test_git_projects as stand  # noqa: E402
from fake_forge import Access, FakeForge  # noqa: E402

GITLAB_ORIGIN = 'https://gitlab.synth-e2e.test'
# Релизная ветка. Текущий контракт не допускает точку в имени ветки, поэтому
# по умолчанию release/r1; с исправлением имён веток — E2E_RELEASE_BRANCH=release/1.0.
RELEASE = os.environ.get('E2E_RELEASE_BRANCH', 'release/r1')
CORP_HOST = 'git.corp-e2e.test'
AUTHORS = {
    'old': {'GIT_AUTHOR_NAME': 'Olga Synth', 'GIT_AUTHOR_EMAIL': 'olga.synth@corp-e2e.test',
            'GIT_COMMITTER_NAME': 'Olga Synth', 'GIT_COMMITTER_EMAIL': 'olga.synth@corp-e2e.test'},
    'new': {'GIT_AUTHOR_NAME': 'Petr Synth', 'GIT_AUTHOR_EMAIL': 'petr.synth@corp-e2e.test',
            'GIT_COMMITTER_NAME': 'Petr Synth', 'GIT_COMMITTER_EMAIL': 'petr.synth@corp-e2e.test'},
}
GUEST = {'GIT_AUTHOR_NAME': 'Guest Agent', 'GIT_AUTHOR_EMAIL': 'guest@vm.invalid',
         'GIT_COMMITTER_NAME': 'Guest Agent', 'GIT_COMMITTER_EMAIL': 'guest@vm.invalid'}
GATEWAY_LAUNCHER = r"""
const http = require('node:http');
const path = require('node:path');
const [gatewayPath, root, published, socket] = process.argv.slice(2);
const { createGitHandler } = require(gatewayPath);
const server = http.createServer(createGitHandler(path.join(root, 'none.json'), root,
    async () => { throw new Error('в режиме хоста движок не вызывается'); }, published, socket));
server.listen(0, '127.0.0.1', () => console.log('port ' + server.address().port));
"""


@dataclass(frozen=True)
class Synthetic:
    alias: str
    forge: str
    provider: str
    repository: str
    base: str
    token: str

    @property
    def write_branch(self) -> str:
        return f'agent/e2e-{self.alias}'

    @property
    def private_url(self) -> str:
        return f'https://{CORP_HOST}/{self.repository}.git'


PROJECTS = (
    Synthetic('alpha', 'gh', 'github', 'synth-org/orders', 'master', 'fixture_e2e_alpha_0601'),
    Synthetic('bravo', 'gl', 'gitlab', 'synth-group/billing', 'master', 'fixture-e2e-bravo-0602'),
    Synthetic('charlie', 'gh', 'github', 'synth-org/catalog', RELEASE, 'fixture_e2e_charlie_0603'),
    Synthetic('delta', 'gl', 'gitlab', 'synth-group/ledger', RELEASE, 'fixture-e2e-delta-0604'),
)
# Видимые гостю ветки: ветка по умолчанию upstream, ветка чтения и ветка записи.
SERVED_REFS = {'HEAD', 'refs/heads/main', 'refs/heads/base', 'refs/heads/work'}


def node_available() -> bool:
    try:
        return subprocess.run(['node', '-e', '0'], capture_output=True, timeout=60).returncode == 0
    except (OSError, subprocess.TimeoutExpired):
        return False


@unittest.skipUnless(node_available(), 'Для сквозного сценария нужен node')
class FourProjectsEndToEnd(stand.ProjectsStand):
    TOKENS = tuple(project.token for project in PROJECTS)

    def setUp(self) -> None:
        super().setUp()
        self.matrix: list[dict[str, str]] = []
        self.addCleanup(self.save_matrix)
        self.forges = {'gh': FakeForge(self.work, 'gh'), 'gl': FakeForge(self.work, 'gl')}
        for forge in self.forges.values():
            self.addCleanup(forge.close)
        self.remotes.write_text(f'https://github.com/ {self.forges["gh"].base}/\n'
                                f'{GITLAB_ORIGIN}/ {self.forges["gl"].base}/\n')
        self.bares = {project.alias: self.build_upstream(project) for project in PROJECTS}
        self.gateway: subprocess.Popen[str] | None = None
        self.addCleanup(self.stop_gateway)

    # Стенд.

    def record(self, alias: str, check: str, ok: bool, detail: str = '') -> None:
        self.matrix.append({'alias': alias, 'check': check, 'result': 'OK' if ok else 'FAIL', 'detail': detail})

    def save_matrix(self) -> None:
        target = os.environ.get('E2E_MATRIX')
        if target:
            Path(target).write_text(json.dumps(self.matrix, ensure_ascii=False, indent=1))

    def check(self, alias: str, name: str, condition: bool, detail: str = '') -> None:
        self.record(alias, name, condition, detail)
        with self.subTest(alias=alias, check=name):
            self.assertTrue(condition, detail)

    def owner_git(self, repository: Path, *arguments: str, author: str = 'new') -> str:
        return self.git('-C', str(repository), *arguments, env=AUTHORS[author])

    def build_upstream(self, project: Synthetic) -> Path:
        """История с маркерами: старая версия файла с хостом и URL, авторы,
        ветки master, релизная, ветка записи, скрытая ветка, тег и
        служебные refs провайдера."""
        forge = self.forges[project.forge]
        bare = forge.root / f'{project.repository}.git'
        bare.parent.mkdir(parents=True, exist_ok=True)
        self.git('init', '-q', '--bare', '--initial-branch=master', str(bare))
        self.git('-C', str(bare), 'config', 'http.receivepack', 'true')
        seed = self.work / f'e2e-seed-{project.alias}'
        self.git('init', '-q', '--initial-branch=master', str(seed))
        files = {
            'app.txt': 'v1\n',
            'config.txt': f'remote = {project.private_url}\nhost = {CORP_HOST}\n',
            'AUTHORS': 'Olga Synth <olga.synth@corp-e2e.test>\n',
        }
        for name, content in files.items():
            (seed / name).write_text(content)
        self.owner_git(seed, 'add', '-A', author='old')
        self.owner_git(seed, 'commit', '-qm', f'CORP-123 импорт из {project.private_url}', author='old')
        (seed / 'config.txt').write_text(f'remote = {project.private_url}\n')
        (seed / 'app.txt').write_text('v2 master\n')
        self.owner_git(seed, 'commit', '-qam', 'CORP-124 убран хост')
        self.owner_git(seed, 'switch', '-qc', RELEASE)
        (seed / 'app.txt').write_text('release-1.0\n')
        self.owner_git(seed, 'commit', '-qam', 'CORP-125 релиз')
        self.owner_git(seed, 'switch', '-qc', 'hidden/corp-e2e', 'master')
        (seed / 'internal.txt').write_text('скрытая ветка владельца\n')
        self.owner_git(seed, 'add', '-A')
        self.owner_git(seed, 'commit', '-qm', 'CORP-999 внутреннее')
        self.owner_git(seed, 'tag', '-a', 'v1.0-corp', '-m', 'CORP тег', RELEASE)
        self.git('-C', str(seed), 'push', '-q', str(bare), 'master', RELEASE, 'hidden/corp-e2e',
                 f'{project.base}:refs/heads/{project.write_branch}', 'v1.0-corp',
                 'hidden/corp-e2e:refs/pull/1/head', 'hidden/corp-e2e:refs/merge-requests/1/head')
        shutil.rmtree(seed)
        self.protect(bare)
        forge.access[project.repository] = Access({project.token}, {project.token})
        return bare

    def upstream_tips(self) -> dict[str, dict[str, str]]:
        return {alias: dict(line.split(' ', 1)[::-1] for line in self.git(
            '-C', str(bare), 'for-each-ref', '--format=%(objectname) %(refname)').splitlines())
            for alias, bare in self.bares.items()}

    def filter_rules(self, project: Synthetic) -> dict[str, object]:
        return {'replace': [
            {'from': project.private_url, 'to': 'https://git.example.invalid/repo.git'},
            {'from': CORP_HOST, 'to': 'git.example.invalid'},
            {'from': 'Olga Synth <olga.synth@corp-e2e.test>', 'to': 'Maintainer <maintainer@example.invalid>'},
        ]}

    AUDIT_RULES = {'domains': ['corp-e2e.test'], 'markers': ['Olga Synth', 'Petr Synth', 'CORP-12']}

    def rules(self, alias: str, kind: str, rules: dict[str, object]) -> subprocess.CompletedProcess[str]:
        return self.manage('vm-git-projects', 'rules', alias, kind, stdin=json.dumps(rules))

    def add_projects(self, with_filter: bool = True) -> None:
        for project in PROJECTS:
            request = {'alias': project.alias, 'provider': project.provider, 'repository': project.repository,
                       'write': True, 'writeBranch': project.write_branch, 'readBranches': {'base': project.base}}
            if project.provider == 'gitlab':
                request['origin'] = GITLAB_ORIGIN
            self.settings('add', request=request, token=project.token)
            self.set_ca(project.alias, self.forges[project.forge].authority.ca_pem)
            result = self.rules(project.alias, 'audit', self.AUDIT_RULES)
            self.assertEqual(result.returncode, 0, result.stderr)
            if with_filter:
                result = self.rules(project.alias, 'filter', self.filter_rules(project))
                self.assertEqual(result.returncode, 0, result.stderr)

    def start_gateway(self) -> str:
        launcher = self.work / 'gateway-launcher.cjs'
        launcher.write_text(GATEWAY_LAUNCHER)
        root = self.work / 'gateway-root'
        root.mkdir(exist_ok=True)
        self.gateway = subprocess.Popen(
            ['node', str(launcher), str(self.project / 'v2/git-gateway.cjs'), str(root), str(self.public),
             str(self.state / 'git-host-ipc/publish.sock')],
            env=self.env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, start_new_session=True)
        assert self.gateway.stdout
        line = self.gateway.stdout.readline()
        self.assertTrue(line.startswith('port '), line)
        return f'http://127.0.0.1:{line.split()[1]}'

    def stop_gateway(self) -> None:
        if self.gateway and self.gateway.poll() is None:
            # Своя группа процессов: node под обёрткой (proot) может не
            # передать SIGTERM, тогда группа завершается SIGKILL.
            os.killpg(self.gateway.pid, signal.SIGTERM)
            try:
                self.gateway.wait(timeout=10)
            except subprocess.TimeoutExpired:
                os.killpg(self.gateway.pid, signal.SIGKILL)
                self.gateway.wait(timeout=30)
        if self.gateway and self.gateway.stdout:
            self.gateway.stdout.close()

    def http(self, url: str) -> tuple[int, bytes]:
        try:
            with urllib.request.urlopen(url, timeout=60) as response:
                return response.status, response.read()
        except urllib.error.HTTPError as error:
            return error.code, error.read()

    def guest(self, *arguments: str, cwd: Path | None = None, check: bool = True) -> subprocess.CompletedProcess[str]:
        result = subprocess.run(['git', *arguments], cwd=cwd, env={**self.env, **GUEST},
                                capture_output=True, text=True, timeout=300)
        if check:
            self.assertEqual(result.returncode, 0, result.stderr)
        return result

    def remote_refs(self, url: str) -> dict[str, str]:
        listing = self.guest('ls-remote', url).stdout
        return {name: oid for oid, name in (line.split('\t') for line in listing.splitlines())}

    def forbidden(self, project: Synthetic) -> tuple[str, ...]:
        owners = {item.repository.split('/')[0] for item in PROJECTS}
        return (CORP_HOST, 'corp-e2e', 'Olga Synth', 'Petr Synth', 'olga.synth', 'petr.synth', 'CORP-',
                *[item.repository for item in PROJECTS], *owners, 'gitlab.synth-e2e', 'localhost:',
                'hidden/corp', 'internal.txt', 'скрытая ветка', 'v1.0-corp', *self.TOKENS,
                *[str(entry['store']) for entry in self.manifest().values()], 'view-', 'Guest Agent')

    def leaks(self, project: Synthetic, data: bytes) -> list[str]:
        return [marker for marker in self.forbidden(project) if marker.encode() in data]

    def mirror_dump(self, url: str, name: str) -> tuple[Path, bytes]:
        mirror = self.work / f'mirror-{name}-{time.monotonic_ns()}'
        self.guest('clone', '-q', '--mirror', url, str(mirror))
        objects = subprocess.run(['git', '-C', str(mirror), 'cat-file', '--batch-all-objects', '--batch'],
                                 env=self.env, capture_output=True).stdout
        refs = self.git('-C', str(mirror), 'for-each-ref', '--format=%(refname) %(objectname)').encode()
        return mirror, objects + refs

    def blocking_findings(self, alias: str) -> list[str]:
        result = self.manage('vm-git-audit', extra={'ALIAS': alias})
        report = self.private / 'projects' / str(self.manifest()[alias]['store']) / 'audit-report.json'
        if not report.is_file():
            return [f'нет отчёта: {result.stderr.strip()}']
        findings = json.loads(report.read_text())
        return [item['rule'] for item in findings['findings']
                if item['rule'] not in ('public-provider-host', 'url-credentials-template')] + \
            ['skipped'] * len(findings['skipped'])

    # Сценарий.

    def workspace(self, base: str, *args: str, check: bool = True) -> subprocess.CompletedProcess[str]:
        client = self.work / 'client.py'
        client.write_text((self.project / 'v2/guest-workspace.py').read_text().replace(
            "'git.agent-docker.test'", repr(base.removeprefix('http://'))))
        result = subprocess.run([sys.executable, str(client), *args], env={**self.env, 'HOME': str(self.work)},
                                text=True, capture_output=True, timeout=60, check=False)
        if check:
            self.assertEqual(result.returncode, 0, result.stderr)
        return result

    def test_workspace_and_guest_rights(self) -> None:
        self.add_projects()
        self.settings('update', 'alpha', request={
            'branchRules': {'write': ['feat/*'], 'read': ['release/*']}, 'baseBranch': 'master'})
        self.sync('alpha')
        self.sync('bravo')
        self.settings('update', 'alpha', request={'workspace': 'suite', 'taskBranch': 'feat/demo'})
        self.settings('update', 'bravo', request={'workspace': 'suite'})
        rejected = self.settings('update', 'alpha', request={'taskBranch': 'master'}, check=False)
        self.assertNotEqual(rejected.returncode, 0)
        base = self.start_gateway()
        help_text = self.workspace(base, 'capabilities', '--help').stdout
        self.assertIn('feat/*', help_text)
        self.assertIn('push=false', help_text)
        summary = self.workspace(base, 'capabilities').stdout
        self.assertIn('видны master, release/*, feat/*', summary)
        self.assertIn('запись feat/*', summary)
        self.assertIn('push закрыт', summary)
        raw = self.workspace(base, 'capabilities', '--json').stdout
        rows = json.loads(raw)['projects']
        self.assertEqual(rows[0]['visible'], ['master', 'release/*', 'feat/*'])
        self.assertEqual([row['alias'] for row in rows], ['alpha', 'bravo'])
        self.assertEqual(rows[0]['taskBranch'], 'feat/demo')
        self.assertFalse(rows[0]['push'])
        self.assertEqual(rows[1]['write'], ['work'])
        for project in PROJECTS:
            for secret in (project.repository, project.token, project.write_branch, project.provider):
                self.assertNotIn(secret, raw)
        self.start_writer()
        self.assertTrue(json.loads(self.workspace(base, 'capabilities', '--json').stdout)['projects'][0]['push'])
        self.assertNotEqual(self.workspace(base, 'workspace', '--task', 'feat/demo', check=False).returncode, 0)
        self.assertFalse((self.work / 'projects').exists())
        self.workspace(base, 'workspace')
        checkout = self.work / 'tasks/suite/feat+demo/alpha'
        self.assertEqual(self.guest('branch', '--show-current', cwd=checkout).stdout.strip(), 'feat/demo')
        self.assertTrue((self.work / 'projects/suite/bravo/.git').is_dir())
        (checkout / 'draft').write_text('local')
        self.workspace(base, 'workspace', 'alpha')
        self.assertEqual((checkout / 'draft').read_text(), 'local')
        self.guest('add', 'draft', cwd=checkout)
        self.guest('commit', '-m', 'test', cwd=checkout)
        self.guest('push', '-u', 'origin', 'HEAD', cwd=checkout)
        self.assertEqual(self.upstream_file(self.bares['alpha'], 'feat/demo', 'draft'), 'local')
        (self.work / 'tasks/suite/feat+other').symlink_to(self.work)
        blocked = self.workspace(base, 'workspace', 'alpha', '--task', 'feat/other', check=False)
        self.assertNotEqual(blocked.returncode, 0)
        self.settings('remove', 'alpha')
        self.assertNotIn('alpha', self.workspace(base, 'capabilities', '--json').stdout)

    def test_named_branches_and_merge(self) -> None:
        project = PROJECTS[0]
        self.settings('add', request={
            'alias': project.alias, 'repository': project.repository, 'baseBranch': 'master',
            'write': True, 'branchRules': {'read': ['release/*'], 'write': ['feat/*', 'fix/one']},
        }, token=project.token)
        self.set_ca(project.alias, self.forges[project.forge].authority.ca_pem)
        self.rules(project.alias, 'filter', self.filter_rules(project)).check_returncode()
        self.rules(project.alias, 'audit', self.AUDIT_RULES).check_returncode()
        self.sync()
        base = self.start_gateway()
        self.start_writer()
        url = f'{base}/{project.alias}.git'
        self.assertEqual(set(self.remote_refs(url)), {'HEAD', 'refs/heads/master', f'refs/heads/{RELEASE}'})
        checkout = self.work / 'client'
        self.guest('clone', '-q', url, str(checkout))
        self.assertEqual(self.guest('branch', '--show-current', cwd=checkout).stdout.strip(), 'master')
        self.guest('switch', '-c', 'feat/123', cwd=checkout)
        (checkout / 'change').write_text('one')
        self.guest('add', 'change', cwd=checkout)
        self.guest('commit', '-m', 'first', cwd=checkout)
        self.guest('push', '-u', 'origin', 'feat/123', cwd=checkout)
        self.guest('merge', '--no-edit', 'origin/' + RELEASE, cwd=checkout)
        self.guest('push', cwd=checkout)
        self.guest('fetch', cwd=checkout)
        head = self.guest('rev-parse', 'HEAD', cwd=checkout).stdout.strip()
        self.assertEqual(self.remote_refs(url)['refs/heads/feat/123'], head)
        upstream = self.bares[project.alias]
        self.assertEqual(self.owner_git(upstream, 'show', 'feat/123:change'), 'one')
        self.assertEqual(self.owner_git(upstream, 'rev-parse', 'feat/123^2'),
                         self.owner_git(upstream, 'rev-parse', RELEASE))
        self.assertIn(CORP_HOST, self.owner_git(upstream, 'show', 'feat/123:config.txt'))
        self.guest('switch', '-c', 'fix/one', 'origin/master', cwd=checkout)
        (checkout / 'patch').write_text('two')
        self.guest('add', 'patch', cwd=checkout)
        self.guest('commit', '-m', 'second', cwd=checkout)
        self.guest('push', '-u', 'origin', 'fix/one', cwd=checkout)
        self.settings('update', project.alias, request={
            'branchRules': {'read': ['release/*'], 'write': ['feat/*', 'fix/one', 'refactoring/*']},
        })
        self.assertEqual(self.manifest(), {})
        self.sync()
        self.assertEqual(self.remote_refs(url)['refs/heads/feat/123'], head)
        self.guest('push', 'origin', 'HEAD:refactoring/copy', cwd=checkout)
        self.assertEqual(self.owner_git(upstream, 'rev-parse', 'refactoring/copy'),
                         self.owner_git(upstream, 'rev-parse', 'fix/one'))
        seed = self.work / 'private-update'
        self.git('clone', '-q', str(upstream), str(seed))
        self.owner_git(seed, 'switch', RELEASE)
        (seed / 'CODEOWNERS').write_text('private')
        self.owner_git(seed, 'add', 'CODEOWNERS')
        self.owner_git(seed, 'commit', '-qm', 'owner update')
        self.owner_git(seed, 'push', '-q', 'origin', RELEASE + ':release/new')
        self.sync()
        self.guest('fetch', cwd=checkout)
        before = self.upstream_tips()
        self.guest('switch', '-c', 'feat/conflict', cwd=checkout)
        self.guest('merge', '--no-edit', 'origin/release/new', cwd=checkout)
        self.assertNotEqual(self.guest('push', 'origin', 'feat/conflict', cwd=checkout, check=False).returncode, 0)
        self.guest('switch', 'fix/one', cwd=checkout)
        for target in ('HEAD:master', f'HEAD:{RELEASE}', 'HEAD:fix/other', 'HEAD:work', ':feat/123',
                       '+HEAD:feat/123', 'HEAD:refs/tags/new'):
            with self.subTest(target=target):
                result = self.guest('push', 'origin', target, cwd=checkout, check=False)
                self.assertNotEqual(result.returncode, 0)
                self.assertNotIn(project.token, result.stderr)
                if target == 'HEAD:fix/other':
                    self.assertIn('запрещена правилами проекта', result.stderr)
        (checkout / 'config.txt').write_text('edited')
        self.guest('commit', '-am', 'filtered', cwd=checkout)
        self.assertNotEqual(self.guest('push', cwd=checkout, check=False).returncode, 0)
        self.assertEqual(self.upstream_tips(), before)

    def test_four_projects_matrix(self) -> None:
        # Отрицательный контроль аудита: без правил фильтрации маркеры в
        # старых версиях файлов останавливают публикацию.
        self.add_projects(with_filter=False)
        blocked = self.sync('alpha', check=False)
        row = self.listing()['alpha']
        self.check('alpha', 'аудит без фильтра блокирует публикацию',
                   blocked.returncode != 0 and not row['served'] and row['reason'] == 'publish',
                   f"rc={blocked.returncode} state={row['state']} reason={row['reason']}")
        for project in PROJECTS:
            result = self.rules(project.alias, 'filter', self.filter_rules(project))
            self.assertEqual(result.returncode, 0, result.stderr)

        # Четыре проекта одновременно.
        synced = self.sync(check=False)
        rows = self.listing()
        for project in PROJECTS:
            row = rows[project.alias]
            self.check(project.alias, 'синхронизация и выдача', row['state'] == 'ok' and row['served'],
                       f"state={row['state']} reason={row['reason']} rc={synced.returncode}")
        base = self.start_gateway()
        self.start_writer()
        url = {project.alias: f'{base}/{project.alias}.git' for project in PROJECTS}

        for project in PROJECTS:
            alias = project.alias
            refs = self.remote_refs(url[alias])
            self.check(alias, 'выдаются только main, base, work', set(refs) == SERVED_REFS, ' '.join(sorted(refs)))
            clone = self.work / f'clone-{alias}'
            self.guest('clone', '-q', '--branch', 'base', url[alias], str(clone))
            expected = 'release-1.0\n' if project.base == RELEASE else 'v2 master\n'
            self.check(alias, f'clone: base = {project.base}', (clone / 'app.txt').read_text() == expected,
                       (clone / 'app.txt').read_text().strip())
            fetched = self.guest('fetch', 'origin', cwd=clone, check=False)
            self.check(alias, 'fetch', fetched.returncode == 0, fetched.stderr.strip())
            history = self.guest('log', '--all', '--format=%an <%ae>|%s', '-p', cwd=clone).stdout
            self.check(alias, 'старые версии файлов в истории очищены',
                       'git.example.invalid' in history and 'host = git.example.invalid' in history
                       and not self.leaks(project, history.encode()),
                       ','.join(self.leaks(project, history.encode())))
            _, dump = self.mirror_dump(url[alias], alias)
            self.check(alias, 'нет маркеров в refs, коммитах и объектах', not self.leaks(project, dump),
                       ','.join(self.leaks(project, dump)))
            responses = b''
            for service in ('git-upload-pack', 'git-receive-pack'):
                responses += self.http(f'{url[alias]}/info/refs?service={service}')[1]
            self.check(alias, 'нет маркеров в ответах шлюза', not self.leaks(project, responses),
                       ','.join(self.leaks(project, responses)))
            findings = self.blocking_findings(alias)
            self.check(alias, 'аудит всех веток и истории', not findings, ','.join(findings))
            for name in ('hidden/corp-e2e', 'master', RELEASE, 'refs/pull/1/head', 'v1.0-corp'):
                missing = self.guest('fetch', url[alias], name, cwd=clone, check=False)
                self.check(alias, f'запрещённый ref {name} не выдаётся', missing.returncode != 0,
                           missing.stderr.strip().splitlines()[-1] if missing.stderr.strip() else '')
        missing_alias = self.http(f'{base}/echo.git/info/refs?service=git-upload-pack')[0]
        self.check('-', 'несуществующий алиас: 404', missing_alias == 404, str(missing_alias))

        # Смена ветки чтения alpha: master → релизная ветка, затем обновления upstream.
        self.settings('update', 'alpha', request={'readBranches': {'base': RELEASE}})
        row = self.listing()['alpha']
        hidden = self.http(f'{url["alpha"]}/info/refs?service=git-upload-pack')[0]
        self.check('alpha', 'смена ветки чтения снимает выдачу до синхронизации',
                   row['syncRequired'] and not row['served'] and hidden == 404,
                   f"syncRequired={row['syncRequired']} served={row['served']} http={hidden}")
        self.sync('alpha')
        clone = self.work / 'clone-alpha'
        self.guest('fetch', 'origin', cwd=clone)
        self.guest('reset', '-q', '--hard', 'origin/base', cwd=clone)
        self.check('alpha', f'после синхронизации base = {RELEASE}',
                   (clone / 'app.txt').read_text() == 'release-1.0\n', (clone / 'app.txt').read_text().strip())
        others = {project.alias: self.remote_refs(url[project.alias]) for project in PROJECTS[1:]}
        for project in PROJECTS:
            seed = self.work / f'update-{project.alias}-{time.monotonic_ns()}'
            source = RELEASE if project.alias == 'alpha' else project.base
            self.git('clone', '-q', '--branch', source, str(self.bares[project.alias]), str(seed))
            (seed / 'update.txt').write_text(f'обновление {project.alias}\n')
            self.owner_git(seed, 'add', '-A')
            self.owner_git(seed, 'commit', '-qm', 'CORP-126 обновление')
            self.forges[project.forge].unprotect(self.bares[project.alias])
            self.git('-C', str(seed), 'push', '-q', 'origin', source)
        for project in PROJECTS:
            self.protect(self.bares[project.alias])
        self.sync()
        for project in PROJECTS:
            clone = self.work / f'clone-{project.alias}'
            self.guest('fetch', '-q', 'origin', cwd=clone)
            content = self.guest('show', 'origin/base:update.txt', cwd=clone, check=False)
            self.check(project.alias, 'обновление base видно после синхронизации',
                       content.stdout == f'обновление {project.alias}\n', content.stderr.strip())
        for alias, before in others.items():
            after = self.remote_refs(url[alias])
            self.check(alias, 'смена ветки alpha не трогает другой проект',
                       after['refs/heads/work'] == before['refs/heads/work'], '')

        # Запись: push каждого проекта только в свою ветку записи.
        tips = self.upstream_tips()
        guests: dict[str, Path] = {}
        for project in PROJECTS:
            alias = project.alias
            guest = self.work / f'work-{alias}'
            self.guest('clone', '-q', '--branch', 'work', url[alias], str(guest))
            (guest / f'e2e-{alias}.txt').write_text(f'правка агента {alias}\n')
            self.guest('add', '-A', cwd=guest)
            self.guest('commit', '-qm', f'Правка агента {alias}', cwd=guest)
            pushed = self.guest('push', 'origin', 'HEAD:work', cwd=guest, check=False)
            content = self.upstream_file(self.bares[alias], project.write_branch, f'e2e-{alias}.txt')
            self.check(alias, f'push work → {project.write_branch}',
                       pushed.returncode == 0 and content == f'правка агента {alias}\n',
                       pushed.stderr.strip().splitlines()[-1] if pushed.returncode else '')
            exported = self.git('-C', str(self.bares[alias]), 'log', '-1', '--format=%an <%ae>',
                                project.write_branch).strip()
            self.check(alias, 'в upstream нет автора гостя', 'guest@vm.invalid' not in exported, exported)
            guests[alias] = guest
        after = self.upstream_tips()
        for project in PROJECTS:
            changed = {name for name in set(tips[project.alias]) | set(after[project.alias])
                       if tips[project.alias].get(name) != after[project.alias].get(name)}
            self.check(project.alias, 'в upstream изменилась только ветка записи',
                       changed == {f'refs/heads/{project.write_branch}'}, ' '.join(sorted(changed)))
            used = self.forges[project.forge].used_tokens(project.repository, writing=True)
            self.check(project.alias, 'запись только своим токеном', used == {project.token},
                       f'{len(used)} токен(ов)')

        # Отказы записи.
        for index, project in enumerate(PROJECTS):
            alias, guest = project.alias, guests[alias]
            other = PROJECTS[(index + 1) % len(PROJECTS)]
            self.guest('commit', '-q', '--allow-empty', '-m', 'Попытка', cwd=guest)
            # Принудительный push: решение принимает сервер, а не клиент git.
            attempts = {
                'master': ['push', 'origin', '+HEAD:refs/heads/master'],
                RELEASE: ['push', 'origin', f'+HEAD:refs/heads/{RELEASE}'],
                'main': ['push', 'origin', '+HEAD:main'],
                'base': ['push', 'origin', '+HEAD:base'],
                f'ветка другого проекта {other.write_branch}': ['push', 'origin', f'+HEAD:refs/heads/{other.write_branch}'],
                f'чужой алиас {other.alias}': ['push', url[other.alias], '+HEAD:work'],
                'несуществующий алиас': ['push', f'{base}/echo.git', '+HEAD:work'],
                'удаление work': ['push', 'origin', ':work'],
                'тег': ['push', 'origin', 'HEAD:refs/tags/agent-tag'],
            }
            before = self.upstream_tips()
            for name, arguments in attempts.items():
                refused = self.guest(*arguments, cwd=guest, check=False)
                lines = [line.strip() for line in refused.stderr.splitlines()]
                reason = next((line for marker in ('agent-docker:', '! [', 'fatal:', 'error:')
                               for line in lines if marker in line), '')
                self.check(alias, f'отказ: {name}', refused.returncode != 0 and not self.leaks(
                    project, refused.stderr.encode()), reason)
            self.check(alias, 'отказы не изменили upstream', self.upstream_tips() == before, '')

        # Отказ одного upstream: временный и подтверждённый.
        delta = PROJECTS[3]
        forge = self.forges[delta.forge]
        forge.set_repository_mode(delta.repository, 'error')
        partial = self.sync(check=False)
        rows = self.listing()
        self.check('delta', 'временный отказ: последняя копия, только чтение',
                   rows['delta']['state'] == 'stale' and rows['delta']['served'] and not rows['delta']['writeOpen']
                   and self.http(f'{url["delta"]}/info/refs?service=git-upload-pack')[0] == 200,
                   f"state={rows['delta']['state']} reason={rows['delta']['reason']} rc={partial.returncode}")
        for project in PROJECTS[:3]:
            fetched = self.guest('fetch', '-q', 'origin', cwd=self.work / f'clone-{project.alias}', check=False)
            self.check(project.alias, 'временный отказ delta не мешает',
                       rows[project.alias]['state'] == 'ok' and fetched.returncode == 0, fetched.stderr.strip())
        forge.set_repository_mode(delta.repository, 'deny')
        self.sync(check=False)
        rows = self.listing()
        status = self.http(f'{url["delta"]}/info/refs?service=git-upload-pack')[0]
        self.check('delta', 'подтверждённый отказ снимает выдачу', rows['delta']['state'] == 'revoked' and status == 404,
                   f"state={rows['delta']['state']} http={status}")
        for project in PROJECTS[:3]:
            fetched = self.guest('fetch', '-q', 'origin', cwd=self.work / f'clone-{project.alias}', check=False)
            self.check(project.alias, 'отзыв delta не мешает', rows[project.alias]['served'] and fetched.returncode == 0,
                       fetched.stderr.strip())
        forge.set_repository_mode(delta.repository, 'ok')
        self.sync()
        self.check('delta', 'после восстановления upstream выдача вернулась',
                   self.listing()['delta']['state'] == 'ok', self.listing()['delta']['state'])

        # Проект только для чтения: запись закрыта на шлюзе.
        self.settings('update', 'delta', request={'write': False})
        self.sync('delta')
        guest = guests['delta']
        self.guest('fetch', '-q', 'origin', cwd=guest)
        refused = self.guest('push', 'origin', 'HEAD:work', cwd=guest, check=False)
        self.check('delta', 'запись в проект только для чтения: 403', refused.returncode != 0 and '403' in refused.stderr,
                   refused.stderr.strip().splitlines()[-1] if refused.stderr.strip() else '')

    @staticmethod
    def protect(bare: Path) -> None:
        """master и релизная ветка защищены у провайдера."""
        hook = bare / 'hooks' / 'pre-receive'
        hook.write_text('#!/bin/sh\nwhile read old new ref; do\n  case "$ref" in\n'
                        f'    refs/heads/master|refs/heads/{RELEASE}) echo "branch is protected" >&2; exit 1 ;;\n'
                        '  esac\ndone\n')
        hook.chmod(0o755)


if __name__ == '__main__':
    unittest.main()
