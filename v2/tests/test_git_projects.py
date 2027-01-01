"""Несколько Git-проектов одной ВМ через зеркала хоста.

Стенд целиком синтетический: «GitHub» и «GitLab» — локальные bare-репозитории,
к которым обёртка git в PATH переписывает настоящие адреса через insteadOf.
Отказ доступа изображает HTTP-сервер с ответом 403, временную недоступность —
закрытый порт. Проверки идут через manage.sh, как у оператора, а публикация из
гостя — через тот же hook и обработчик, что вызывает шлюз.

ForgeProjectsTest работает с подставными GitLab и GitHub по HTTPS (fake_forge):
частный CA у каждого, токены с правами по репозиториям, защищённые ветки,
ответы 503 и 403 и зависшее соединение. Все адреса и ключи вымышленные, живое
состояние atrice не используется: каталог состояния временный, docker подменён.

    python3 -m unittest v2/tests/test_git_projects.py
"""

import http.server
import importlib.util
import json
import os
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from fake_forge import FakeForge  # noqa: E402

SOURCE = Path(__file__).resolve().parents[2]
GITHUB_TOKEN = 'fixture_github_token_0101'
GITLAB_TOKEN = 'fixture.gitlab-token-0202'
GITLAB_ORIGIN = 'https://gitlab.fixture-9d2a.test'
OWNER = {'GIT_AUTHOR_NAME': 'Ivan Petrov', 'GIT_AUTHOR_EMAIL': 'ivan.petrov@corp.example',
         'GIT_COMMITTER_NAME': 'Ivan Petrov', 'GIT_COMMITTER_EMAIL': 'ivan.petrov@corp.example'}
GUEST = {'GIT_AUTHOR_NAME': 'Guest Agent', 'GIT_AUTHOR_EMAIL': 'guest@vm.invalid',
         'GIT_COMMITTER_NAME': 'Guest Agent', 'GIT_COMMITTER_EMAIL': 'guest@vm.invalid'}
SECRETS = (GITHUB_TOKEN, GITLAB_TOKEN, 'gitlab.fixture-9d2a', 'owner/alpha', 'group/sub/beta',
           'agent/task', 'Ivan Petrov', 'corp.example')


class DeniedUpstream(http.server.BaseHTTPRequestHandler):
    def do_GET(self) -> None:
        self.send_response(403)
        self.send_header('Content-Length', '0')
        self.end_headers()

    def log_message(self, *arguments: object) -> None:
        pass


# Подмена docker: состояние шлюза задают FAKE_GATEWAY (пусто — контейнера нет,
# direct или mirror) и FAKE_IMAGE=old (образ без поддержки проектов).
DOCKER_STUB = r'''#!/bin/bash
case " $* " in
    *" ps "*) if [[ -n ${FAKE_GATEWAY:-} ]]; then echo cid0; fi ;;
    *" config --images "*) echo proxy-image ;;
    " inspect "*'{{.Image}}'*) echo running-proxy-image ;;
    " inspect "*)
        case ${FAKE_GATEWAY:-} in
            direct) printf 'true\n/config/git %s/git false\n' "$FAKE_STATE" ;;
            mirror) printf 'true\n/host-git %s/git-host-public false\n/config/git %s/git-host-empty/config false\n/mirror %s/git-host-empty/mirror true\n' \
                "$FAKE_STATE" "$FAKE_STATE" "$FAKE_STATE" ;;
        esac ;;
    " run "*) if [[ ${FAKE_IMAGE:-} = old && " $* " = *" running-proxy-image "* && " $* " = *" --host-projects "* ]]; then exit 1; fi ;;
esac
exit 0
'''


class ProjectsStand(unittest.TestCase):
    """Стенд: временный каталог состояния ВМ, копия v2 и подставные upstream."""

    VM = 'vm-07'
    TOKENS: tuple[str, ...] = (GITHUB_TOKEN, GITLAB_TOKEN)

    def setUp(self) -> None:
        workspace = tempfile.TemporaryDirectory()
        self.addCleanup(workspace.cleanup)
        self.work = Path(workspace.name).resolve()
        self.project = self.work / 'project'
        self.project.mkdir()
        shutil.copy(SOURCE / '.env.example', self.project / '.env.example')
        shutil.copytree(SOURCE / 'v2', self.project / 'v2', ignore=shutil.ignore_patterns('tests'))
        self.state_root = self.work / 'state'
        self.state = self.state_root / self.VM
        self.state.mkdir(parents=True)
        (self.state / 'resources').write_text('2 1024 8\n')
        (self.state / 'upstream').write_text('http://127.0.0.1:1\n')
        self.private = self.state / 'git-host-private'
        self.public = self.state / 'git-host-public'
        self.bin = self.work / 'bin'
        self.bin.mkdir()
        self.remotes = self.work / 'remotes.txt'
        real_git = shutil.which('git')
        assert real_git
        (self.bin / 'git').write_text(
            '#!/bin/bash\nargs=()\n'
            f'while read -r prefix target; do args+=(-c "url.$target.insteadOf=$prefix"); done < "{self.remotes}"\n'
            f'exec {real_git} "${{args[@]}}" "$@"\n')
        (self.bin / 'docker').write_text(DOCKER_STUB)
        for tool in ('git', 'docker'):
            (self.bin / tool).chmod(0o755)
        self.env = {key: value for key, value in os.environ.items()
                    if not key.startswith('GIT_') and key not in ('VM', 'ALIAS', 'REPO')}
        self.env.update(PATH=f'{self.bin}:{os.environ["PATH"]}', V2_STATE_DIR=str(self.state_root),
                        GIT_CONFIG_NOSYSTEM='1', GIT_CONFIG_GLOBAL=os.devnull, GIT_TERMINAL_PROMPT='0',
                        GIT_HOST_DENIAL_CONFIRM_DELAY='0.1', FAKE_STATE=str(self.state))
        self.github = self.work / 'upstreams/github'
        self.gitlab = self.work / 'upstreams/gitlab'
        self.reset_remotes()
        self.alpha = self.upstream(self.github / 'owner/alpha.git', 'alpha.txt', 'альфа\n')
        self.beta = self.upstream(self.gitlab / 'group/sub/beta.git', 'beta.txt', 'бета\n')
        self.writer: subprocess.Popen[str] | None = None
        self.addCleanup(self.stop_writer)

    # Стенд.

    def reset_remotes(self, extra: str = '') -> None:
        self.remotes.write_text(f'https://github.com/ file://{self.github}/\n'
                                f'{GITLAB_ORIGIN}/ file://{self.gitlab}/\n{extra}')

    def git(self, *arguments: str, env: dict[str, str] | None = None, check: bool = True) -> str:
        result = subprocess.run(['git', *arguments], env={**self.env, **(env or {})}, capture_output=True,
                                text=True, timeout=120)
        if check:
            self.assertEqual(result.returncode, 0, result.stderr)
        return result.stdout

    def upstream(self, bare: Path, name: str, content: str) -> Path:
        bare.parent.mkdir(parents=True, exist_ok=True)
        self.git('init', '-q', '--bare', '--initial-branch=main', str(bare))
        seed = self.work / f'seed-{bare.stem}'
        self.git('clone', '-q', str(bare), str(seed))
        (seed / name).write_text(content)
        (seed / '.github').mkdir()
        (seed / '.github/CODEOWNERS').write_text('* @ivan-petrov\n')
        self.git('-C', str(seed), 'add', '-A')
        self.git('-C', str(seed), 'commit', '-qm', 'Внутреннее сообщение владельца', env=OWNER)
        self.git('-C', str(seed), 'push', '-q', 'origin', 'main', 'main:agent/task')
        return bare

    def manage(self, target: str, *arguments: str, stdin: str = '', token: str | None = None,
               extra: dict[str, str] | None = None) -> subprocess.CompletedProcess[str]:
        env = {**self.env, 'VM': self.VM, **(extra or {})}
        pass_fds: tuple[int, ...] = ()
        command = ['bash', str(self.project / 'v2/manage.sh'), target, *arguments]
        reader = None
        if token is not None:
            reader, writer = os.pipe()
            os.write(writer, (token + '\n').encode())
            os.close(writer)
            env['GIT_TOKEN_FD'] = '7'
            # Дескриптор 7 у самого unittest может использовать соседний поток.
            # Переносим канал только в дочернем процессе, до запуска manage.sh.
            pass_fds = (reader,)
            if reader != 7:
                command = ['bash', '-c', 'exec 7<&"$1"- || exit 1; shift; exec "$@"',
                           'pipe-to-7', str(reader), *command]
        try:
            return subprocess.run(command, env=env,
                                  input=stdin, capture_output=True, text=True, timeout=300, pass_fds=pass_fds)
        finally:
            if reader is not None:
                os.close(reader)

    def settings(self, *arguments: str, request: dict[str, object] | None = None,
                 token: str | None = None, check: bool = True) -> subprocess.CompletedProcess[str]:
        result = self.manage('vm-git-projects', *arguments, stdin=json.dumps(request or {}), token=token)
        if check:
            self.assertEqual(result.returncode, 0, result.stderr)
        for secret in self.TOKENS:
            self.assertNotIn(secret, result.stdout + result.stderr)
        return result

    def add_two_projects(self) -> None:
        added = json.loads(self.settings('add', request={
            'provider': 'github', 'repository': 'owner/alpha', 'write': True, 'writeBranch': 'agent/task',
        }, token=GITHUB_TOKEN).stdout)
        self.assertEqual(added, {'alias': 'p1', 'guestUrl': 'http://git.agent-docker.test/p1.git'})
        added = json.loads(self.settings('add', request={
            'provider': 'gitlab', 'origin': GITLAB_ORIGIN + '/', 'repository': 'group/sub/beta',
            'write': True, 'writeBranch': 'agent/task',
        }, token=GITLAB_TOKEN).stdout)
        self.assertEqual(added['alias'], 'p2')

    def sync(self, alias: str = '', check: bool = True,
             extra: dict[str, str] | None = None) -> subprocess.CompletedProcess[str]:
        result = self.manage('vm-git-projects-sync', extra={**({'ALIAS': alias} if alias else {}), **(extra or {})})
        if check:
            self.assertEqual(result.returncode, 0, result.stderr)
        for secret in self.TOKENS:
            self.assertNotIn(secret, result.stdout + result.stderr)
        return result

    def set_ca(self, alias: str, pem: str | None) -> subprocess.CompletedProcess[str]:
        if pem is None:
            return self.settings('ca', alias, 'clear')
        result = self.manage('vm-git-projects', 'ca', alias, 'set', stdin=pem)
        self.assertEqual(result.returncode, 0, result.stderr)
        return result

    def heads(self, repository: Path) -> dict[str, str]:
        listing = self.git('-C', str(repository), 'for-each-ref', '--format=%(refname) %(objectname)', 'refs/heads/')
        return dict(line.split(' ', 1) for line in listing.splitlines())

    def state_snapshot(self) -> dict[str, str]:
        """Файлы и ссылки каталога состояния с содержимым, кроме файлов блокировок.

        Пустые каталоги не учитываются: их заранее создаёт compose() при опросе
        шлюза, и на выдачу они не влияют.
        """
        snapshot = {}
        for path in sorted(self.state_root.rglob('*')):
            relative = str(path.relative_to(self.state_root))
            if path.name.endswith('.lock'):
                continue
            if path.is_symlink():
                snapshot[relative] = 'link:' + os.readlink(path)
            elif path.is_file():
                snapshot[relative] = path.read_bytes().hex()
        return snapshot

    def upstream_commit(self, bare: Path, files: dict[str, str], branches: tuple[str, ...] = ('main',)) -> None:
        seed = self.work / f'update-{time.monotonic_ns()}'
        self.git('clone', '-q', str(bare), str(seed))
        for name, content in files.items():
            (seed / name).write_text(content)
        self.git('-C', str(seed), 'add', '-A')
        self.git('-C', str(seed), 'commit', '-qm', 'Обновление владельца', env=OWNER)
        self.git('-C', str(seed), 'push', '-q', 'origin', *[f'HEAD:{branch}' for branch in branches])

    def manifest(self) -> dict[str, dict[str, object]]:
        manifest = json.loads((self.public / 'projects.json').read_text())
        self.assertEqual(set(manifest), {'version', 'projects'})
        for entry in manifest['projects'].values():
            self.assertEqual(set(entry), {'store', 'write', 'access'})
            self.assertEqual(set(entry['access']), {'base', 'read', 'write', 'workspace', 'taskBranch'})
        return manifest['projects']

    def listing(self) -> dict[str, dict[str, object]]:
        return {row['alias']: row for row in json.loads(self.settings('list').stdout)['projects']}

    def served(self, alias: str) -> Path:
        """Путь, который шлюз отдал бы гостю по /<alias>.git."""
        entry = self.manifest()[alias]
        root = self.public / 'projects' / str(entry['store'])
        return root / (root / 'current').read_text().strip() / 'clean.git'

    def guest_clone(self, alias: str, branch: str = 'work') -> Path:
        guest = self.work / f'guest-{alias}-{time.monotonic_ns()}'
        self.git('clone', '-q', '--branch', branch, str(self.served(alias)), str(guest))
        return guest

    def start_writer(self) -> Path:
        self.writer = subprocess.Popen(['bash', str(self.project / 'v2/manage.sh'), 'vm-git-host-writer'],
                                       env={**self.env, 'VM': self.VM}, stdout=subprocess.PIPE,
                                       stderr=subprocess.STDOUT, text=True, start_new_session=True)
        socket_path = self.state / 'git-host-ipc/publish.sock'
        deadline = time.monotonic() + 30
        while not socket_path.is_socket():
            # Вывод читается только у завершившегося обработчика: чтение из
            # работающего заблокировало бы тест навсегда.
            if self.writer.poll() is not None:
                self.fail(self.writer.stdout.read() if self.writer.stdout else 'обработчик публикации завершился')
            self.assertLess(time.monotonic(), deadline)
            time.sleep(0.05)
        return socket_path

    def stop_writer(self) -> None:
        if self.writer:
            # vm-git-host-writer запускает обработчик в подоболочке через exec:
            # завершать нужно всю группу, иначе обработчик переживёт тест.
            try:
                os.killpg(self.writer.pid, signal.SIGTERM)
            except ProcessLookupError:
                pass
            self.writer.wait(timeout=30)
        if self.writer and self.writer.stdout:
            self.writer.stdout.close()

    def guest_push(self, alias: str, guest: Path, socket_path: Path, claimed: str | None = None,
                   generation_of: str | None = None) -> subprocess.CompletedProcess[str]:
        """Повторяет путь шлюза: временная копия снимка с hook публикации на хосте."""
        source = self.served(generation_of or alias)
        receive = self.work / f'receive-{time.monotonic_ns()}'
        receive.mkdir()
        bare = receive / 'clean.git'
        self.git('clone', '-q', '--bare', '--no-tags', '--template=', str(source), str(bare))
        self.git('-C', str(bare), 'config', 'receive.denyNonFastForwards', 'true')
        (bare / 'hooks').mkdir()
        hook = bare / 'hooks/pre-receive'
        hook.write_text(f'#!/bin/sh\nexec {sys.executable} {self.project / "v2/host-push-hook.py"}\n')
        hook.chmod(0o700)
        env = {'AT_PUBLISH_SOCKET': str(socket_path), 'AT_PUBLISHED_VIEW': source.parent.name,
               'AT_PUBLISH_PROJECT': claimed or alias, 'TMPDIR': str(receive)}
        return subprocess.run(['git', '-C', str(guest), 'push', str(bare), 'HEAD:work'],
                              env={**self.env, **env}, capture_output=True, text=True, timeout=300)

    def commit(self, guest: Path, name: str, content: str) -> None:
        (guest / name).write_text(content)
        self.git('-C', str(guest), 'add', name)
        self.git('-C', str(guest), 'commit', '-qm', 'Правка агента', env=GUEST)

    def upstream_file(self, bare: Path, branch: str, name: str) -> str | None:
        result = subprocess.run(['git', '-C', str(bare), 'show', f'{branch}:{name}'], env=self.env,
                                capture_output=True, text=True)
        return result.stdout if result.returncode == 0 else None

    def assert_clean(self, clean: Path) -> None:
        dump = subprocess.run(['git', '-C', str(clean), 'cat-file', '--batch-all-objects', '--batch'],
                              env=self.env, capture_output=True).stdout
        refs = self.git('-C', str(clean), 'for-each-ref', '--format=%(refname)')
        for secret in SECRETS:
            self.assertNotIn(secret.encode(), dump + refs.encode(), secret)


class BranchPolicyTest(ProjectsStand):
    def test_profile_shared_only_on_same_server_and_rotated_together(self) -> None:
        request = {'repository': 'owner/alpha', 'profile': 'team', 'baseBranch': 'main', 'branchRules': {}}
        self.settings('add', request=request, token=GITHUB_TOKEN)
        self.settings('add', request={**request, 'repository': 'owner/other'})
        catalog = self.private / 'projects.json'
        self.assertEqual(catalog.read_text().count(GITHUB_TOKEN), 1)
        self.assertEqual(self.listing()['p2']['profile'], 'team')
        for change in ({'provider': 'gitlab', 'origin': GITLAB_ORIGIN}, {'profile': 'unknown'}):
            result = self.settings('add', request={**request, **change}, check=False)
            self.assertNotEqual(result.returncode, 0)
        self.sync('p1')
        self.assertIn('p1', self.manifest())
        rejected = self.settings('update', 'p2', request={}, token=GITLAB_TOKEN, check=False)
        self.assertNotEqual(rejected.returncode, 0)
        self.assertIn('p1', self.manifest())
        self.settings('update', 'p2', request={}, token=GITHUB_TOKEN[::-1])
        self.assertEqual(self.manifest(), {})
        self.assertNotIn(GITHUB_TOKEN, catalog.read_text())
        self.assertNotIn('team', (self.public / 'projects.json').read_text())
        self.settings('remove', 'p1')
        self.assertEqual(list(self.listing()), ['p2'])
        self.assertEqual(catalog.read_text().count(GITHUB_TOKEN[::-1]), 1)
        self.settings('remove', 'p2')
        self.assertEqual(self.listing(), {})
        self.assertNotIn(GITHUB_TOKEN[::-1], catalog.read_text())

    def test_masks_and_legacy_claims(self) -> None:
        request = {'repository': 'owner/alpha', 'baseBranch': 'agent/base', 'write': True}
        for pattern in ('*', 'feat*', 'agent/*', 'main', 'master', 'feat/../x', 'test/x', 'feat/**', 'refs:bad'):
            with self.subTest(pattern=pattern):
                rules = {'read': ['test/*'], 'write': [pattern]}
                result = self.settings('add', request={**request, 'branchRules': rules},
                                       token=GITHUB_TOKEN, check=False)
                self.assertNotEqual(result.returncode, 0)
        self.settings('add', request={**request, 'branchRules': {'write': ['feat/*']}}, token=GITHUB_TOKEN)
        for change in ({'writeBranch': 'feat/a'}, {'branchRules': {'write': ['feat/team/*']}}):
            self.assertNotEqual(self.settings('add', request={**request, **change},
                                              token=GITHUB_TOKEN, check=False).returncode, 0)
        other = self.state_root / 'vm-08'
        other.mkdir()
        (other / 'resources').write_text('2 1024 8\n')
        (other / 'upstream').write_text((self.state / 'upstream').read_text())
        result = self.manage('vm-git-projects', 'add', extra={'VM': 'vm-08'}, token=GITHUB_TOKEN,
                             stdin=json.dumps({**request, 'writeBranch': 'feat/a'}))
        self.assertIn('vm-07', result.stderr)
        self.assertNotEqual(result.returncode, 0)

    def test_sync_prunes_removed_branches_and_follows_upstream(self) -> None:
        self.settings('add', request={'repository': 'owner/alpha', 'baseBranch': 'main',
                                      'branchRules': {'read': ['agent/*']}}, token=GITHUB_TOKEN)
        self.sync()
        self.assertEqual(self.git('-C', str(self.served('p1')), 'branch', '--list', 'agent/*').strip(), 'agent/task')
        self.git('-C', str(self.alpha), 'branch', '-d', 'agent/task')
        self.git('-C', str(self.alpha), 'branch', 'agent/new')
        self.sync()
        self.assertEqual(self.git('-C', str(self.served('p1')), 'branch', '--list', 'agent/*').strip(), 'agent/new')


class GitProjectsTest(ProjectsStand):
    """Каталог, выдача и публикация на локальных upstream через file://."""

    def test_two_providers_are_isolated_with_equal_branch_names(self) -> None:
        self.add_two_projects()
        self.assertEqual(self.manifest(), {}, 'до синхронизации ничего не выдаётся')
        self.sync()
        manifest = self.manifest()
        self.assertEqual(sorted(manifest), ['p1', 'p2'])
        self.assertNotEqual(manifest['p1']['store'], manifest['p2']['store'])
        self.assertTrue(manifest['p1']['write'] and manifest['p2']['write'])
        public_text = (self.public / 'projects.json').read_text()
        for secret in SECRETS:
            self.assertNotIn(secret, public_text)
        for alias in ('p1', 'p2'):
            self.assert_clean(self.served(alias))
        alpha_guest = self.guest_clone('p1')
        beta_guest = self.guest_clone('p2')
        self.assertTrue((alpha_guest / 'alpha.txt').exists() and not (alpha_guest / 'beta.txt').exists())
        self.assertTrue((beta_guest / 'beta.txt').exists() and not (beta_guest / 'alpha.txt').exists())
        self.assertFalse((alpha_guest / '.github').exists())

        socket_path = self.start_writer()
        self.commit(alpha_guest, 'from-guest.txt', 'только альфа\n')
        pushed = self.guest_push('p1', alpha_guest, socket_path)
        self.assertEqual(pushed.returncode, 0, pushed.stderr)
        self.assertEqual(self.upstream_file(self.alpha, 'agent/task', 'from-guest.txt'), 'только альфа\n')
        self.assertIsNone(self.upstream_file(self.beta, 'agent/task', 'from-guest.txt'))
        author = self.git('-C', str(self.alpha), 'log', '-1', '--format=%an <%ae>', 'agent/task')
        self.assertEqual(author, 'agent-docker <agent-docker@localhost>\n')

        # Коммит снимка p1, заявленный как публикация в p2: ветки называются
        # одинаково, но поколение снимка чужое, и хост это отклоняет.
        self.commit(alpha_guest, 'cross.txt', 'чужое назначение\n')
        beta_before = self.git('-C', str(self.beta), 'rev-parse', 'agent/task')
        crossed = self.guest_push('p1', alpha_guest, socket_path, claimed='p2')
        self.assertNotEqual(crossed.returncode, 0)
        self.assertEqual(self.git('-C', str(self.beta), 'rev-parse', 'agent/task'), beta_before)
        self.assertIsNone(self.upstream_file(self.alpha, 'agent/task', 'cross.txt'))
        for secret in SECRETS:
            self.assertNotIn(secret, crossed.stderr)

        # Неизвестный алиас тоже отклоняется без подробностей.
        unknown = self.guest_push('p1', alpha_guest, socket_path, claimed='p9')
        self.assertNotEqual(unknown.returncode, 0)

    def test_one_upstream_under_two_aliases_but_one_writer(self) -> None:
        self.add_two_projects()
        reader = json.loads(self.settings('add', request={
            'alias': 'docs', 'provider': 'github', 'repository': 'owner/alpha', 'write': False,
        }, token=GITHUB_TOKEN).stdout)
        self.assertEqual(reader['alias'], 'docs')
        refused = self.settings('add', request={
            'provider': 'github', 'repository': 'Owner/Alpha', 'write': True, 'writeBranch': 'agent/task',
        }, token=GITHUB_TOKEN, check=False)
        self.assertNotEqual(refused.returncode, 0)
        self.assertIn('уже открыта для записи', refused.stderr)
        other_branch = self.settings('add', request={
            'provider': 'github', 'repository': 'owner/alpha', 'write': True, 'writeBranch': 'agent/second',
        }, token=GITHUB_TOKEN)
        self.assertEqual(json.loads(other_branch.stdout)['alias'], 'p3')
        for alias in ('alpha', 'github', 'my-gitlab', 'owner', 'alpha-copy', 'Upper', 'p-'):
            with self.subTest(alias=alias):
                revealing = self.settings('add', request={
                    'alias': alias, 'provider': 'github', 'repository': 'owner/alpha',
                }, token=GITHUB_TOKEN, check=False)
                self.assertNotEqual(revealing.returncode, 0)
        self.sync()
        socket_path = self.start_writer()
        guest = self.guest_clone('docs', branch='main')
        self.assertFalse(self.manifest()['docs']['write'])
        self.commit(guest, 'docs.txt', 'попытка записи\n')
        denied = self.guest_push('docs', guest, socket_path)
        self.assertNotEqual(denied.returncode, 0)
        self.assertIsNone(self.upstream_file(self.alpha, 'agent/task', 'docs.txt'))

    def test_limit_of_sixteen_projects(self) -> None:
        for index in range(16):
            self.settings('add', request={'provider': 'github', 'repository': f'owner/r{index}'},
                          token=GITHUB_TOKEN)
        aliases = sorted(self.listing(), key=lambda alias: int(alias[1:]))
        self.assertEqual(aliases, [f'p{index}' for index in range(1, 17)])
        extra = self.settings('add', request={'provider': 'github', 'repository': 'owner/extra'},
                              token=GITHUB_TOKEN, check=False)
        self.assertNotEqual(extra.returncode, 0)
        self.assertIn('16', extra.stderr)

    def test_temporary_outage_serves_last_copy_read_only(self) -> None:
        self.add_two_projects()
        self.sync()
        p2_view = self.served('p2')
        self.reset_remotes(f'{GITLAB_ORIGIN}/group/sub/beta.git http://127.0.0.1:1/beta.git\n')
        failed = self.sync(check=False)
        self.assertNotEqual(failed.returncode, 0)
        self.assertIn('p1 обновлён', failed.stdout)
        self.assertIn('последняя проверенная копия только для чтения', failed.stderr)
        manifest = self.manifest()
        self.assertEqual(sorted(manifest), ['p1', 'p2'])
        self.assertFalse(manifest['p2']['write'])
        self.assertTrue(manifest['p1']['write'])
        self.assertEqual(self.served('p2'), p2_view)
        rows = self.listing()
        self.assertEqual(rows['p2']['state'], 'stale')
        self.assertRegex(str(rows['p2']['lastSuccess']), r'^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ$')
        self.assertNotEqual(rows['p2']['lastAttempt'], None)
        status = self.manage('vm-git-status')
        self.assertEqual(status.returncode, 0, status.stderr)
        self.assertIn('выдаётся последняя проверенная копия только для чтения', status.stdout)
        self.assertIn('Последняя проверенная копия: ' + str(rows['p2']['lastSuccess']), status.stdout)
        self.assertNotIn(GITHUB_TOKEN, status.stdout)
        self.assertNotIn(GITLAB_TOKEN, status.stdout)

        socket_path = self.start_writer()
        guest = self.guest_clone('p2')
        self.commit(guest, 'offline.txt', 'нельзя\n')
        denied = self.guest_push('p2', guest, socket_path)
        self.assertNotEqual(denied.returncode, 0)

        self.reset_remotes()
        self.sync()
        self.assertTrue(self.manifest()['p2']['write'])
        self.assertEqual(self.listing()['p2']['state'], 'ok')

    def test_revoked_access_stops_delivery_immediately(self) -> None:
        self.add_two_projects()
        self.sync()
        server = http.server.ThreadingHTTPServer(('127.0.0.1', 0), DeniedUpstream)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        port = server.server_address[1]
        self.reset_remotes(f'https://github.com/owner/alpha.git http://127.0.0.1:{port}/alpha.git\n')
        result = self.sync(check=False)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn('p1 снят с выдачи', result.stderr)
        self.assertEqual(sorted(self.manifest()), ['p2'])
        self.assertEqual(self.listing()['p1']['state'], 'revoked')
        for secret in SECRETS:
            self.assertNotIn(secret, result.stdout + result.stderr)

    def test_settings_change_unpublishes_until_sync(self) -> None:
        self.add_two_projects()
        self.sync()
        self.settings('update', 'p1', request={'write': False})
        self.assertEqual(sorted(self.manifest()), ['p2'], 'сужение доступа действует сразу')
        self.assertTrue(self.listing()['p1']['syncRequired'])
        self.sync('p1')
        self.assertEqual(sorted(self.manifest()), ['p1', 'p2'])
        self.assertFalse(self.manifest()['p1']['write'])
        self.settings('rules', 'p2', 'filter', request={'exclude': ['beta.txt'], 'replace': []})
        self.assertEqual(sorted(self.manifest()), ['p1'], 'новые правила фильтра снимают старый снимок')
        self.sync('p2')
        guest = self.guest_clone('p2')
        self.assertFalse((guest / 'beta.txt').exists())
        self.assertFalse(self.private.joinpath('projects', str(self.manifest()['p1']['store']),
                                               'filter-rules.json').exists(), 'правила раздельные')
        self.settings('update', 'p2', request={'alias': 'work-b'})
        self.assertEqual(sorted(self.manifest()), ['p1', 'work-b'])
        changed = self.settings('update', 'p1', request={'repository': 'owner/other'}, check=False)
        self.assertNotEqual(changed.returncode, 0, 'смена репозитория требует нового токена')
        old_store = self.manifest()['p1']['store']
        self.settings('remove', 'p1')
        self.assertEqual(sorted(self.manifest()), ['work-b'])
        self.assertFalse((self.public / 'projects' / str(old_store)).exists())
        self.assertFalse((self.private / 'projects' / str(old_store)).exists())

    def test_disable_turns_off_every_alias(self) -> None:
        self.add_two_projects()
        self.sync()
        disabled = self.manage('vm-git-host-disable')
        self.assertEqual(disabled.returncode, 0, disabled.stderr)
        self.assertEqual(self.manifest(), {})
        self.settings('update', 'p1', request={'write': True, 'writeBranch': 'agent/task'})
        self.assertEqual(self.manifest(), {}, 'изменение настроек не возвращает выдачу')
        self.sync()
        self.assertEqual(sorted(self.manifest()), ['p1', 'p2'])



class LegacyStand(ProjectsStand):
    """Стенд прежнего режима: одно зеркало /project.git на хосте."""

    LEGACY = {'repository': 'owner/alpha', 'token': GITHUB_TOKEN, 'write': True, 'writeBranch': 'agent/task'}

    def legacy_setup(self) -> Path:
        legacy = self.state / 'git'
        legacy.mkdir(exist_ok=True)
        (legacy / 'repository.json').write_text(json.dumps(self.LEGACY))
        result = self.manage('vm-git-host-sync')
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertFalse((self.public / 'projects.json').exists(), 'прежний режим не создаёт манифест')
        return self.public / (self.public / 'current').read_text().strip() / 'clean.git'


class MigrationTest(LegacyStand):
    """Явный перенос /project.git в каталог и откат без смены адреса и SHA."""

    def test_rollback_cannot_drop_project_rules(self) -> None:
        self.legacy_setup()
        self.settings('migrate')
        self.settings('update', 'project', request={'baseBranch': 'main', 'branchRules': {'write': ['feat/*']}})
        self.sync()
        before = self.manifest()
        result = self.settings('rollback', check=False)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn('branchRules', result.stderr)
        self.assertEqual(self.manifest(), before)
        self.assertFalse((self.state / 'git/repository.json').exists())

    def test_migration_keeps_project_url_and_shas_and_rolls_back(self) -> None:
        legacy_view = self.legacy_setup()
        legacy_heads = self.heads(legacy_view)
        guest = self.work / 'guest-legacy'
        self.git('clone', '-q', '--branch', 'work', str(legacy_view), str(guest))

        refused = self.settings('add', request={'provider': 'github', 'repository': 'owner/other'},
                                token=GITHUB_TOKEN, check=False)
        self.assertIn('migrate', refused.stderr, 'перенос только явный')

        migrated = json.loads(self.settings('migrate').stdout)
        self.assertEqual(migrated, {'alias': 'project', 'guestUrl': 'http://git.agent-docker.test/project.git'})
        manifest = self.manifest()
        self.assertEqual(list(manifest), ['project'])
        self.assertTrue(manifest['project']['write'])
        self.assertEqual(self.heads(self.served('project')), legacy_heads, 'SHA /project.git сохранены')
        self.assertFalse((self.public / 'current').exists())
        self.assertFalse((self.state / 'git/repository.json').exists(), 'копия токена в прежнем месте удалена')
        self.assertFalse((self.private / 'engine').exists())
        row = self.listing()['project']
        self.assertEqual((row['state'], row['served'], row['syncRequired']), ('ok', True, False))

        # Гость продолжает прежнюю историю: его клон до переноса публикуется.
        socket_path = self.start_writer()
        self.commit(guest, 'after-migration.txt', 'после переноса\n')
        pushed = self.guest_push('project', guest, socket_path)
        self.assertEqual(pushed.returncode, 0, pushed.stderr)
        self.assertEqual(self.upstream_file(self.alpha, 'agent/task', 'after-migration.txt'), 'после переноса\n')
        self.sync()
        after_sync = self.heads(self.served('project'))
        self.assertEqual(after_sync['refs/heads/main'], legacy_heads['refs/heads/main'])
        self.git('-C', str(guest), 'fetch', '-q', str(self.served('project')), 'work')
        self.assertEqual(self.git('-C', str(guest), 'rev-parse', 'FETCH_HEAD').strip(),
                         self.git('-C', str(guest), 'rev-parse', 'HEAD').strip())

        self.settings('add', request={'provider': 'gitlab', 'origin': GITLAB_ORIGIN,
                                      'repository': 'group/sub/beta'}, token=GITLAB_TOKEN)
        blocked = self.settings('rollback', check=False)
        self.assertNotEqual(blocked.returncode, 0)
        self.assertIn('только проект project', blocked.stderr)
        self.settings('remove', 'p1')

        # Оборванная пересборка проекта: откат переноса ждёт её разбора.
        journal = self.private / 'projects' / str(self.manifest()['project']['store']) / 'switch.journal'
        journal.write_text('target\tview-0000000000\n')
        pending = self.settings('rollback', check=False)
        self.assertNotEqual(pending.returncode, 0)
        self.assertIn('Незавершённое переключение', pending.stderr)
        journal.unlink()

        before_rollback = self.heads(self.served('project'))
        self.settings('rollback')
        self.assertFalse((self.private / 'projects.json').exists())
        self.assertFalse((self.public / 'projects.json').exists())
        self.assertFalse((self.private / 'projects').exists() and any((self.private / 'projects').iterdir()))
        restored = self.public / (self.public / 'current').read_text().strip() / 'clean.git'
        self.assertEqual(self.heads(restored), before_rollback, 'откат сохраняет SHA')
        self.assertEqual(json.loads((self.state / 'git/repository.json').read_text()), self.LEGACY)
        again = self.manage('vm-git-host-sync')
        self.assertEqual(again.returncode, 0, again.stderr)
        current = self.public / (self.public / 'current').read_text().strip() / 'clean.git'
        self.assertEqual(self.heads(current), before_rollback, 'прежний режим продолжает ту же историю')

    def test_migration_refuses_before_any_change(self) -> None:
        legacy = self.state / 'git'
        legacy.mkdir()
        (legacy / 'repository.json').write_text(json.dumps(self.LEGACY))

        def refused(expected: str, extra: dict[str, str] | None = None) -> None:
            before = self.state_snapshot()
            result = self.manage('vm-git-projects', 'migrate', extra=extra)
            self.assertNotEqual(result.returncode, 0)
            self.assertIn(expected, result.stderr)
            self.assertNotIn(GITHUB_TOKEN, result.stdout + result.stderr)
            self.assertEqual(self.state_snapshot(), before, expected)

        refused('Нет опубликованной копии')
        view = self.legacy_setup()
        refused('прямом режиме', {'FAKE_GATEWAY': 'direct'})
        refused('не поддерживает Git-проекты', {'FAKE_GATEWAY': 'mirror', 'FAKE_IMAGE': 'old'})
        # Правила аудита, которые нарушает опубликованная копия, останавливают перенос.
        rules = self.private / 'audit-rules.json'
        rules.write_text(json.dumps({'markers': ['альфа']}))
        refused('не проходит аудит публикации')
        rules.unlink()
        # Изменённое содержимое правил фильтрации — тоже, даже без смены времени файла.
        policy = self.private / 'filter-rules.json'
        policy.write_text(json.dumps({'exclude': ['alpha.txt']}))
        os.utime(policy, (0, 0))
        refused('зеркало не построено')
        policy.unlink()
        main = self.git('-C', str(view), 'rev-parse', 'main').strip()
        self.git('-C', str(view), 'update-ref', 'refs/heads/stray', main)
        refused('не совпадает с зеркалом движка')
        self.git('-C', str(view), 'update-ref', '-d', 'refs/heads/stray')
        # Отчёт аудита не создаёт файл правил и не блокирует перенос.
        report = self.manage('vm-git-audit')
        self.assertEqual(report.returncode, 0, report.stderr)
        self.assertFalse(rules.exists())
        migrated = self.manage('vm-git-projects', 'migrate', extra={'FAKE_GATEWAY': 'mirror'})
        self.assertEqual(migrated.returncode, 0, migrated.stderr)
        refused('уже создан')

    def test_failure_inside_switch_restores_legacy_state(self) -> None:
        view = self.legacy_setup()
        before = self.state_snapshot()
        heads = self.heads(view)
        # Нечитаемый каталог в снимке ломает копирование уже после переноса движка.
        blocker = view.parent / 'blocker'
        blocker.mkdir()
        blocker.chmod(0)
        try:
            result = self.manage('vm-git-projects', 'migrate')
        finally:
            blocker.chmod(0o700)
            blocker.rmdir()
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(self.state_snapshot(), before, 'сбой посреди переноса возвращает прежнее состояние')
        self.assertTrue((self.private / 'engine' / 'secret').is_file())
        self.assertEqual(self.heads(view), heads)
        migrated = self.manage('vm-git-projects', 'migrate')
        self.assertEqual(migrated.returncode, 0, migrated.stderr)
        self.assertEqual(self.heads(self.served('project')), heads)



class RebuildTest(LegacyStand):
    """Пересборка обезличенной истории (F7) и точное исключение пути из фильтра (F4)."""

    # Секрет и большой бинарный файл собираются во время выполнения.
    LEAK = 'ghp_' + 'B' * 36

    def big_binary(self) -> str:
        return '\0' + 'x' * (3 * 1024 * 1024)

    def poisoned_history(self) -> Path:
        """Как на живом хосте: неудачная синхронизация уже продвинула движок
        снимком с утечкой, и каждый следующий кандидат несёт его в истории."""
        view = self.legacy_setup()
        self.upstream_commit(self.alpha, {'config.txt': f'token={self.LEAK}\n'})
        leaked = self.manage('vm-git-host-sync')
        self.assertNotEqual(leaked.returncode, 0, 'утечка не публикуется')
        self.assertIn('аудит публикации не пройден', leaked.stderr)
        self.upstream_commit(self.alpha, {'config.txt': 'token=${TOKEN}\n'})
        still = self.manage('vm-git-host-sync')
        self.assertNotEqual(still.returncode, 0, 'старая версия в истории кандидата тоже блокирует')
        self.assertEqual(self.public / (self.public / 'current').read_text().strip() / 'clean.git', view)
        return view

    def test_rebuild_publishes_audited_history_and_keeps_old_mirror(self) -> None:
        old_view = self.poisoned_history()
        old_heads = self.heads(old_view)
        guest = self.work / 'guest-old'
        self.git('clone', '-q', '--branch', 'work', str(old_view), str(guest))
        self.commit(guest, 'local.txt', 'неопубликованная правка\n')

        # F4: бинарный файл больше предела аудита исключается точным путём.
        seed = self.work / 'binary-seed'
        self.git('clone', '-q', str(self.alpha), str(seed))
        (seed / 'tool.deb').write_text(self.big_binary())
        self.git('-C', str(seed), 'add', '-A')
        self.git('-C', str(seed), 'commit', '-qm', 'Бинарный файл', env=OWNER)
        self.git('-C', str(seed), 'push', '-q', 'origin', 'HEAD:main')
        skipped = self.manage('vm-git-host-rebuild')
        self.assertNotEqual(skipped.returncode, 0, 'непроверяемый файл блокирует публикацию')
        self.assertTrue((self.private / 'audit-rebuild-candidate.json').is_file())
        self.assertEqual(self.heads(old_view), old_heads)
        (self.private / 'filter-rules.json').write_text(json.dumps({'exclude': ['tool.deb']}))

        rebuilt = self.manage('vm-git-host-rebuild')
        self.assertEqual(rebuilt.returncode, 0, rebuilt.stderr)
        self.assertNotIn(self.LEAK, rebuilt.stdout + rebuilt.stderr)
        current = self.public / (self.public / 'current').read_text().strip() / 'clean.git'
        self.assertNotEqual(current, old_view)
        new_heads = self.heads(current)
        # SHA снимка определяет дерево: main изменился, неизменная work совпадает.
        self.assertNotEqual(new_heads['refs/heads/main'], old_heads['refs/heads/main'])
        for branch in new_heads:
            self.assertEqual(self.git('-C', str(current), 'rev-list', '--count', branch).strip(), '1')
        dump = subprocess.run(['git', '-C', str(current), 'cat-file', '--batch-all-objects', '--batch'],
                              env=self.env, capture_output=True).stdout
        self.assertNotIn(self.LEAK.encode(), dump)
        self.assertNotIn(b'tool.deb', subprocess.run(['git', '-C', str(current), 'ls-tree', '-r', 'main'],
                                                       env=self.env, capture_output=True).stdout)
        self.assertTrue((current.parent / '.filtered').is_file())

        retired = sorted((self.private / 'retired').iterdir())[-1]
        self.assertTrue((retired / 'engine' / 'secret').is_file(), 'прежний движок сохранён')
        self.assertEqual(self.heads(retired / 'views' / old_view.parent.name / 'clean.git'), old_heads)
        self.git('-C', str(current), 'bundle', 'verify', '-q', str(retired / 'published.bundle'))
        report = json.loads((retired / 'audit-rebuilt.json').read_text())
        self.assertEqual(report['skipped'], [])
        self.assertFalse([item for item in report['findings']
                          if item['rule'] not in ('public-provider-host', 'url-credentials-template')])

        # Гость сохраняет всё полным bundle, а неопубликованные коммиты переносит
        # патчами: SHA основы после пересборки другие, тонкий bundle не применится.
        bundle = self.work / 'guest-backup.bundle'
        self.git('-C', str(guest), 'bundle', 'create', '-q', str(bundle), '--branches')
        self.git('-C', str(guest), 'format-patch', '-q', '-o', str(self.work / 'guest-patches'), 'origin/work..work')
        fresh = self.work / 'guest-fresh'
        self.git('clone', '-q', '--branch', 'work', str(current), str(fresh))
        self.git('-C', str(fresh), 'bundle', 'verify', '-q', str(bundle))
        patches = sorted(str(path) for path in (self.work / 'guest-patches').iterdir())
        self.git('-C', str(fresh), 'am', '-q', *patches, env=GUEST)
        self.assertEqual((fresh / 'local.txt').read_text(), 'неопубликованная правка\n')

        # Откат возвращает прежнюю копию; пересобранная тоже сохраняется.
        rolled = self.manage('vm-git-host-rebuild-rollback')
        self.assertEqual(rolled.returncode, 0, rolled.stderr)
        restored = self.public / (self.public / 'current').read_text().strip() / 'clean.git'
        self.assertEqual(self.heads(restored), old_heads)
        back = self.private / 'retired' / (retired.name + '-rolled-back')
        self.assertEqual(self.heads(back / 'views' / current.parent.name / 'clean.git'), new_heads)
        again = self.manage('vm-git-host-rebuild-rollback', extra={'REBUILD': retired.name})
        self.assertNotEqual(again.returncode, 0, 'повторный откат той же пересборки не выполняется')

    def test_failed_rebuild_changes_nothing(self) -> None:
        self.legacy_setup()
        self.upstream_commit(self.alpha, {'config.txt': f'token={self.LEAK}\n'})
        before = self.state_snapshot()
        failed = self.manage('vm-git-host-rebuild')
        self.assertNotEqual(failed.returncode, 0)
        self.assertNotIn(self.LEAK, failed.stdout + failed.stderr)
        after = self.state_snapshot()
        report = 'vm-07/git-host-private/audit-rebuild-candidate.json'
        self.assertIn(report, after)
        self.assertNotIn(self.LEAK.encode().hex(), after.pop(report))
        self.assertEqual(after, before)

    def test_rebuild_then_migration_keeps_rebuilt_shas(self) -> None:
        self.poisoned_history()
        rebuilt = self.manage('vm-git-host-rebuild')
        self.assertEqual(rebuilt.returncode, 0, rebuilt.stderr)
        heads = self.heads(self.public / (self.public / 'current').read_text().strip() / 'clean.git')
        self.settings('migrate')
        self.assertEqual(self.heads(self.served('project')), heads)
        retired = list((self.private / 'retired').iterdir())
        self.assertEqual(len(retired), 1, 'перенос не трогает сохранённое прежнее зеркало')

    def test_project_rebuild_by_alias(self) -> None:
        legacy = self.state / 'git'
        if legacy.exists():
            shutil.rmtree(legacy)
        self.add_two_projects()
        self.sync()
        before = self.heads(self.served('p1'))
        p2_before = self.heads(self.served('p2'))
        missing = self.manage('vm-git-host-rebuild')
        self.assertIn('ALIAS', missing.stderr)
        old_view = self.served('p1')
        rebuilt = self.manage('vm-git-host-rebuild', extra={'ALIAS': 'p1'})
        self.assertEqual(rebuilt.returncode, 0, rebuilt.stderr)
        # В режиме снимков SHA определяет дерево: неизменная ветка из одного
        # снимка после пересборки сохраняет SHA, но снимок и движок новые.
        self.assertNotEqual(self.served('p1'), old_view)
        self.assertEqual(self.heads(self.served('p1')), before)
        store = self.manifest()['p1']['store']
        self.assertTrue(any((self.private / 'projects' / str(store) / 'retired').iterdir()))
        self.assertEqual(self.heads(self.served('p2')), p2_before, 'другой проект не затронут')
        row = self.listing()['p1']
        self.assertEqual((row['state'], row['served'], row['syncRequired']), ('ok', True, False))


class SwitchFaultTest(LegacyStand):
    """Отказ посреди переключения пересборки и её отката (регрессия ревью 0003).

    Обёртки mv и mktemp один раз отказывают на заданном пути: переименование
    или запись указателя, перенос движка или снимка. После отказа состояние
    должно совпадать с прежним до байта: движок и выдаваемый снимок одного
    поколения. Режим kill обрывает процесс SIGKILL, без ловушек: такое
    переключение доводится или откатывается под блокировкой следующей
    командой.
    """

    FAULT_WRAPPER = r"""#!/bin/bash
target=${@: -1}
tool=${0##*/}
pattern_var=FAULT_${tool^^}_PATTERN mode_var=FAULT_${tool^^}_MODE
pattern=${!pattern_var:-}
flag=$FAULT_FLAG.$tool
# В файле флага — сколько совпадений пропустить до отказа.
if [[ -n $pattern && $target == $pattern && -f $flag ]] && skip=$(<"$flag") && (( skip > 0 )); then
    printf '%s\n' $(( skip - 1 )) > "$flag"
elif [[ -n $pattern && $target == $pattern ]] && rm -- "$flag" 2>/dev/null; then
    case ${!mode_var:-fail} in
        kill) kill -KILL "$PPID"; sleep 10 ;;
        kill-after) "$REAL" "$@" && kill -KILL "$PPID"; sleep 10 ;;
        unwritable) printf '%s\n' "${target%/*}/missing/.current.fault"; exit 0 ;;
    esac
    printf 'внедрённый отказ: %s\n' "${0##*/}" >&2
    exit 1
fi
exec "$REAL" "$@"
"""

    def setUp(self) -> None:
        super().setUp()
        for tool in ('mv', 'mktemp'):
            real = shutil.which(tool)
            assert real
            wrapper = self.bin / tool
            wrapper.write_text(self.FAULT_WRAPPER.replace('"$REAL"', real))
            wrapper.chmod(0o755)
        self.flag = self.work / 'fault-armed'

    def faulty(self, target: str, tool: str, pattern: str, mode: str = 'fail',
               also: tuple[str, str, str, int] | None = None) -> subprocess.CompletedProcess[str]:
        """Команда с однократным отказом утилиты tool на пути pattern.

        also — второй однократный отказ другой утилиты в той же команде:
        (утилита, путь, режим, сколько совпадений пропустить)."""
        env = {'FAULT_FLAG': str(self.flag)}
        faults = [(tool, pattern, mode, 0)] + ([also] if also else [])
        for name, glob, kind, skip in faults:
            Path(f'{self.flag}.{name}').write_text(f'{skip}\n')
            env[f'FAULT_{name.upper()}_PATTERN'] = glob
            env[f'FAULT_{name.upper()}_MODE'] = kind
        result = self.manage(target, extra=env)
        for name, glob, _, _ in faults:
            self.assertFalse(Path(f'{self.flag}.{name}').exists(), f'отказ {glob} не сработал')
        return result

    def current(self) -> str:
        return (self.public / 'current').read_text().strip()

    def secret(self) -> bytes:
        return (self.private / 'engine' / 'secret').read_bytes()

    POINTER_FAULTS = (
        ('mktemp', '*/git-host-public/.current.*', 'fail'),
        ('mktemp', '*/git-host-public/.current.*', 'unwritable'),
        ('mv', '*/git-host-public/current', 'fail'),
    )

    def test_failed_rebuild_switch_restores_previous_generation(self) -> None:
        self.legacy_setup()
        before = self.state_snapshot()
        faults = (('mv', '*/retired/*/engine', 'fail'), ('mv', '*/git-host-private/engine', 'fail'),
                  ('mv', '*/git-host-public/view-*', 'fail'), *self.POINTER_FAULTS)
        for tool, pattern, mode in faults:
            with self.subTest(tool=tool, pattern=pattern, mode=mode):
                result = self.faulty('vm-git-host-rebuild', tool, pattern, mode)
                self.assertNotEqual(result.returncode, 0)
                self.assertIn('Прежняя копия выдаётся без изменений', result.stderr)
                self.assertEqual(self.state_snapshot(), before)
        rebuilt = self.manage('vm-git-host-rebuild')
        self.assertEqual(rebuilt.returncode, 0, rebuilt.stderr)
        self.assertEqual(len(list((self.private / 'retired').iterdir())), 1, 'неудачные попытки не оставили меток')

    def test_failed_rollback_switch_restores_rebuilt_generation(self) -> None:
        self.legacy_setup()
        old_view, old_secret = self.current(), self.secret()
        rebuilt = self.manage('vm-git-host-rebuild')
        self.assertEqual(rebuilt.returncode, 0, rebuilt.stderr)
        new_view = self.current()
        before = self.state_snapshot()
        faults = (('mv', '*-rolled-back/engine', 'fail'), ('mv', '*/git-host-private/engine', 'fail'),
                  ('mv', '*/git-host-public/view-*', 'fail'), *self.POINTER_FAULTS)
        for tool, pattern, mode in faults:
            with self.subTest(tool=tool, pattern=pattern, mode=mode):
                result = self.faulty('vm-git-host-rebuild-rollback', tool, pattern, mode)
                self.assertNotEqual(result.returncode, 0)
                self.assertIn('Выдаётся пересобранная копия без изменений', result.stderr)
                self.assertEqual(self.state_snapshot(), before)
        # Сбой уборки после переключения не отменяет откат: копия только не
        # перенесена в rolled-back и остаётся на месте.
        late = self.faulty('vm-git-host-rebuild-rollback', 'mv', '*-rolled-back/views/view-*')
        self.assertEqual(late.returncode, 0, late.stderr)
        self.assertIn(new_view, late.stderr)
        self.assertEqual((self.current(), self.secret()), (old_view, old_secret))
        self.assertTrue((self.public / new_view / 'clean.git').is_dir(), 'пересобранная копия не удалена')

    def engines_and_views(self) -> tuple[set[bytes], set[str]]:
        """Все движки (по секрету) и снимки (по имени) в каталогах хранилища."""
        secrets = {path.read_bytes() for path in self.state.glob('git-host-*/**/engine/secret')}
        views = {path.parent.name for path in self.state.glob('git-host-*/**/view-*/clean.git')}
        return secrets, views

    def assert_recovery_failure_then_retry(self, target: str, reverse: tuple[str, int],
                                           before: dict[str, str], served: str) -> None:
        """Переключение отказало на указателе, а восстановление — на обратном
        переносе reverse. Журнал, черновик, оба движка и все снимки должны
        сохраниться, код выхода — 1; после снятия отказа следующая команда
        под блокировкой завершает откат, и состояние побайтно прежнее."""
        journal = self.private / 'switch.journal'
        kept = self.engines_and_views()
        failed = self.faulty(target, 'mktemp', '*/git-host-public/.current.*', also=('mv', reverse[0], 'fail', reverse[1]))
        self.assertEqual(failed.returncode, 1, failed.stderr)
        self.assertIn('не откатилось', failed.stderr)
        self.assertNotIn('без изменений', failed.stderr)
        self.assertTrue(journal.is_file(), 'журнал сохранён')
        self.assertEqual(self.current(), served)
        secrets, views = self.engines_and_views()
        self.assertTrue(kept[0] <= secrets and kept[1] <= views, 'движки и снимки не удалены')
        refused = self.manage('vm-git-projects', 'migrate')
        self.assertIn('Незавершённое переключение', refused.stderr)

        retried = self.manage('vm-git-audit')
        self.assertEqual(retried.returncode, 0, retried.stderr)
        self.assertFalse(journal.exists())
        self.assertEqual(list(self.private.glob('rebuild.*')), [], 'черновик убран после отката')
        after = self.state_snapshot()
        after.pop('vm-07/git-host-private/audit-report.json')
        self.assertEqual(after, before)

    def test_failed_rebuild_recovery_keeps_stage_and_journal_until_retry(self) -> None:
        """Регрессия ревью 0004: ловушка удаляла черновик с новым движком,
        хотя журнал ещё ссылался на него, и откат больше не мог завершиться."""
        self.legacy_setup()
        served = self.current()
        # Совпадения прямых шагов пропускаются: перенос нового движка на место
        # и снимка черновика при его синхронизации.
        for reverse in (('*/rebuild.*/private/engine', 0), ('*/git-host-private/engine', 1),
                        ('*/rebuild.*/public/view-*', 1)):
            with self.subTest(reverse=reverse):
                before = self.state_snapshot()
                self.assert_recovery_failure_then_retry('vm-git-host-rebuild', reverse, before, served)
                (self.private / 'audit-report.json').unlink()

    def test_failed_rollback_recovery_keeps_both_engines(self) -> None:
        self.legacy_setup()
        rebuilt = self.manage('vm-git-host-rebuild')
        self.assertEqual(rebuilt.returncode, 0, rebuilt.stderr)
        served = self.current()
        for reverse in (('*/retired/*Z/engine', 0), ('*/git-host-private/engine', 1),
                        ('*/retired/*Z/views/view-*', 0)):
            with self.subTest(reverse=reverse):
                before = self.state_snapshot()
                self.assert_recovery_failure_then_retry('vm-git-host-rebuild-rollback', reverse, before, served)
                (self.private / 'audit-report.json').unlink()

    def test_killed_switch_is_finished_or_undone_under_lock(self) -> None:
        self.legacy_setup()
        old_view, old_secret = self.current(), self.secret()
        before = self.state_snapshot()
        journal = self.private / 'switch.journal'

        # Обрыв до указателя: движок новый, выдаётся прежний снимок.
        killed = self.faulty('vm-git-host-rebuild', 'mv', '*/git-host-public/current', 'kill')
        self.assertEqual(killed.returncode, 137, killed.stderr)
        self.assertTrue(journal.is_file())
        self.assertEqual(self.current(), old_view)
        self.assertNotEqual(self.secret(), old_secret, 'стенд воспроизводит разные поколения')
        # Миграция не начинается, пока переключение не разобрано.
        refused = self.manage('vm-git-projects', 'migrate')
        self.assertNotEqual(refused.returncode, 0)
        self.assertIn('Незавершённое переключение', refused.stderr)
        # Любая команда под блокировкой хранилища сначала откатывает его.
        audit = self.manage('vm-git-audit')
        self.assertEqual(audit.returncode, 0, audit.stderr)
        self.assertFalse(journal.exists())
        after = self.state_snapshot()
        after.pop('vm-07/git-host-private/audit-report.json')
        self.assertEqual(after, before)

        # Обрыв сразу после указателя: переключение состоялось и доводится.
        committed = self.faulty('vm-git-host-rebuild', 'mv', '*/git-host-public/current', 'kill-after')
        self.assertEqual(committed.returncode, 137, committed.stderr)
        new_view, new_secret = self.current(), self.secret()
        self.assertNotEqual((new_view, new_secret), (old_view, old_secret))
        synced = self.manage('vm-git-host-sync')
        self.assertEqual(synced.returncode, 0, synced.stderr)
        self.assertFalse(journal.exists())
        self.assertEqual(self.secret(), new_secret)
        self.assertEqual(list(self.private.glob('rebuild.*')), [], 'черновик пересборки убран')
        retired = sorted((self.private / 'retired').iterdir())[-1]
        self.assertTrue((retired / 'views' / old_view / 'clean.git').is_dir(),
                        'доводка перенесла прежний снимок в retired, синхронизация его не удалила')
        rolled = self.manage('vm-git-host-rebuild-rollback')
        self.assertEqual(rolled.returncode, 0, rolled.stderr)
        self.assertEqual((self.current(), self.secret()), (old_view, old_secret))


class PushPublicationTest(ProjectsStand):
    """Граница между записью в upstream и последующим аудитом/выдачей.

    Блокер пилота 0.1.2 поверх 0013: задание публикации (git-push-worker)
    ограничивает память и процессорное время жёсткими лимитами, а пул разбора
    поднимал жёсткий лимит процессора — setrlimit отказывал, полный аудит
    кандидата падал общим отказом уже после записи в upstream. Гость видел
    «pre-receive hook declined», статус оставался ok.
    """

    MARKER = 'https://git.corp-synth.test/x'

    def binary_history(self) -> None:
        """Историческое зеркало (ветка чтения) с чистыми TTF и DOCX: их разбор
        запускает пул процессов разбора."""
        import synthetic_binaries as synth
        seed = self.work / 'binary-seed'
        self.git('clone', '-q', str(self.alpha), str(seed))
        (seed / 'fonts').mkdir()
        (seed / 'fonts/App.ttf').write_bytes(synth.sfnt({1: 'App Sans', 4: 'App Sans Regular'}))
        (seed / 'manual.docx').write_bytes(synth.docx([['Руководство']]))
        self.git('-C', str(seed), 'add', '-A')
        self.git('-C', str(seed), 'commit', '-qm', 'Ресурсы', env=OWNER)
        self.git('-C', str(seed), 'push', '-q', 'origin', 'main', 'main:agent/task')
        self.settings('add', request={'alias': 'hist', 'provider': 'github', 'repository': 'owner/alpha',
                                      'write': True, 'writeBranch': 'agent/task', 'readBranches': {'base': 'main'}},
                      token=GITHUB_TOKEN)
        rules = self.manage('vm-git-projects', 'rules', 'hist', 'audit', stdin=json.dumps({'domains': ['corp-synth.test']}))
        self.assertEqual(rules.returncode, 0, rules.stderr)
        self.sync('hist')

    def agent_commits(self) -> list[str]:
        log = self.git('-C', str(self.alpha), 'log', '--format=%s', 'agent/task')
        return [line for line in log.splitlines() if line == 'Правка агента']

    def row(self) -> dict[str, object]:
        return self.listing()['hist']

    def store_public(self) -> Path:
        return self.public / 'projects' / str(self.manifest()['hist']['store'])

    def test_push_into_history_with_binaries_under_writer_limits(self) -> None:
        self.binary_history()
        socket_path = self.start_writer()
        guest = self.guest_clone('hist')
        for number in (1, 2):
            with self.subTest(push=number):
                self.commit(guest, f'test{number}.txt', f'тест {number}\n')
                pushed = self.guest_push('hist', guest, socket_path)
                self.assertEqual(pushed.returncode, 0, pushed.stderr)
                self.assertEqual(len(self.agent_commits()), number)
                self.assertTrue((self.guest_clone('hist') / f'test{number}.txt').is_file(), 'выдача обновлена')
                row = self.row()
                self.assertEqual((row['state'], row['writeOpen'], row['reason']), ('ok', True, None))

    def test_confirmed_upstream_write_with_failed_local_publication(self) -> None:
        self.binary_history()
        socket_path = self.start_writer()
        guest = self.guest_clone('hist')
        self.commit(guest, 'test.txt', 'тест\n')
        before = (self.store_public() / 'current').read_text()
        last_success = self.row()['lastSuccess']
        # Сбой локальной выдачи уже после записи в upstream: каталог копии
        # проекта недоступен для записи.
        self.store_public().chmod(0o555)
        try:
            pushed = self.guest_push('hist', guest, socket_path)
            self.assertNotEqual(pushed.returncode, 0)
            self.assertIn('Изменения записаны в upstream', pushed.stderr)
            self.assertIn('Повторять push не нужно', pushed.stderr)
            self.assertEqual(len(self.agent_commits()), 1, 'запись в upstream подтверждена')
            row = self.row()
            self.assertEqual((row['state'], row['reason'], row['served'], row['writeOpen'], row['lastSuccess']),
                             ('stale', 'publish', True, False, last_success), 'точный статус')
            self.assertFalse(self.manifest()['hist']['write'], 'запись закрыта до синхронизации')
            self.assertEqual((self.store_public() / 'current').read_text(), before, 'выдаётся прежняя копия')
            retry = self.guest_push('hist', guest, socket_path)
            self.assertNotEqual(retry.returncode, 0)
            self.assertEqual(len(self.agent_commits()), 1, 'повтор не пишет в upstream второй раз')
        finally:
            self.store_public().chmod(0o700)
        self.sync('hist')
        row = self.row()
        self.assertEqual((row['state'], row['writeOpen'], row['reason']), ('ok', True, None))
        fresh = self.guest_clone('hist')
        self.assertEqual((fresh / 'test.txt').read_text(), 'тест\n')
        self.assertEqual(self.git('-C', str(fresh), 'rev-parse', 'HEAD'), self.git('-C', str(guest), 'rev-parse', 'HEAD'),
                         'гость продолжает со своего коммита: история не разошлась')
        self.commit(guest, 'test2.txt', 'второй\n')
        pushed = self.guest_push('hist', guest, socket_path)
        self.assertEqual(pushed.returncode, 0, pushed.stderr)
        self.assertEqual(len(self.agent_commits()), 2)

    def test_audit_after_upstream_write_keeps_publication_closed(self) -> None:
        self.binary_history()
        socket_path = self.start_writer()
        guest = self.guest_clone('hist')
        self.commit(guest, 'test.txt', 'тест\n')
        # Владелец тем временем добавил в ветку чтения запрещённое содержимое.
        self.upstream_commit(self.alpha, {'leak.txt': f'{self.MARKER}\n'})
        pushed = self.guest_push('hist', guest, socket_path)
        self.assertNotEqual(pushed.returncode, 0)
        self.assertIn('Изменения записаны в upstream', pushed.stderr)
        self.assertNotIn('corp-synth', pushed.stderr)
        self.assertEqual(len(self.agent_commits()), 1)
        row = self.row()
        self.assertEqual((row['state'], row['reason'], row['writeOpen']), ('stale', 'publish', False))
        self.assertIsNone(self.upstream_file(self.served('hist'), 'main', 'leak.txt'), 'кандидат с находкой не выдан')
        again = self.sync('hist', check=False)
        self.assertNotEqual(again.returncode, 0, 'обязательный аудит по-прежнему останавливает выдачу')
        self.assertEqual(self.row()['state'], 'stale')


class BaseBranchTest(ProjectsStand):
    """Базовая ветка проекта (baseBranch): гость видит её как main, от неё
    строится новая ветка записи. Upstream: ветка по умолчанию master, база
    test, ветки записи ещё нет. Режимы зеркала: снимки и историческая проекция."""

    PILOT_BRANCH = 'agent/atrice-pilot-test'
    MODES = {'снимки': {}, 'история': {'release': 'release/1.0'}}

    def setUp(self) -> None:
        super().setUp()
        self.pilot = self.github / 'owner/pilot.git'
        self.git('init', '-q', '--bare', '--initial-branch=master', str(self.pilot))
        seed = self.work / 'pilot-seed'
        self.git('init', '-q', '--initial-branch=master', str(seed))
        (seed / 'app.txt').write_text('master\n')
        self.git('-C', str(seed), 'add', '-A')
        self.git('-C', str(seed), 'commit', '-qm', 'Основная ветка', env=OWNER)
        self.git('-C', str(seed), 'switch', '-qc', 'release/1.0')
        (seed / 'app.txt').write_text('release\n')
        self.git('-C', str(seed), 'commit', '-qam', 'Релиз', env=OWNER)
        self.git('-C', str(seed), 'switch', '-qc', 'test', 'master')
        (seed / 'app.txt').write_text('test\n')
        (seed / 'test-only.txt').write_text('только в test\n')
        self.git('-C', str(seed), 'add', '-A')
        self.git('-C', str(seed), 'commit', '-qm', 'Тестовая ветка', env=OWNER)
        self.git('-C', str(seed), 'push', '-q', str(self.pilot), 'master', 'test', 'release/1.0')

    # Стенд.

    def add_pilot(self, alias: str = 'proj', reads: dict[str, str] | None = None, base: str | None = 'test',
                  branch: str | None = None, check: bool = True) -> subprocess.CompletedProcess[str]:
        request: dict[str, object] = {'alias': alias, 'provider': 'github', 'repository': 'owner/pilot',
                                      'write': True, 'writeBranch': branch or self.PILOT_BRANCH,
                                      'readBranches': reads or {}}
        if base is not None:
            request['baseBranch'] = base
        return self.settings('add', request=request, token=GITHUB_TOKEN, check=check)

    def tip(self, branch: str) -> str | None:
        result = subprocess.run(['git', '-C', str(self.pilot), 'rev-parse', '-q', '--verify', f'refs/heads/{branch}'],
                                env=self.env, capture_output=True, text=True)
        return result.stdout.strip() or None

    def default_branch(self) -> str:
        return self.git('-C', str(self.pilot), 'symbolic-ref', 'HEAD').strip()

    def served_heads(self, alias: str) -> dict[str, str]:
        return self.heads(self.served(alias))

    def owner_commit(self, branch: str, files: dict[str, str]) -> None:
        seed = self.work / f'owner-{time.monotonic_ns()}'
        self.git('clone', '-q', '--branch', branch, str(self.pilot), str(seed))
        for name, content in files.items():
            (seed / name).write_text(content)
        self.git('-C', str(seed), 'add', '-A')
        self.git('-C', str(seed), 'commit', '-qm', f'Обновление {branch}', env=OWNER)
        self.git('-C', str(seed), 'push', '-q', 'origin', branch)

    def push_to(self, alias: str, guest: Path, socket_path: Path, target: str) -> subprocess.CompletedProcess[str]:
        """Как guest_push, но в произвольную ссылку гостя (путь шлюза: hook на хосте)."""
        source = self.served(alias)
        receive = self.work / f'receive-{time.monotonic_ns()}'
        receive.mkdir()
        bare = receive / 'clean.git'
        self.git('clone', '-q', '--bare', '--no-tags', '--template=', str(source), str(bare))
        (bare / 'hooks').mkdir()
        hook = bare / 'hooks/pre-receive'
        hook.write_text(f'#!/bin/sh\nexec {sys.executable} {self.project / "v2/host-push-hook.py"}\n')
        hook.chmod(0o700)
        env = {'AT_PUBLISH_SOCKET': str(socket_path), 'AT_PUBLISHED_VIEW': source.parent.name,
               'AT_PUBLISH_PROJECT': alias, 'TMPDIR': str(receive)}
        return subprocess.run(['git', '-C', str(guest), 'push', str(bare), f'+HEAD:{target}'],
                              env={**self.env, **env}, capture_output=True, text=True, timeout=300)

    # Проверки.

    def test_base_is_guest_main_and_root_of_new_write_branch(self) -> None:
        socket_path: Path | None = None
        for mode, reads in self.MODES.items():
            with self.subTest(mode=mode):
                alias = 'snap' if not reads else 'hist'
                branch = self.PILOT_BRANCH + ('-hist' if reads else '')
                self.add_pilot(alias, reads, branch=branch)
                self.sync(alias)
                self.assertEqual(self.listing()[alias]['baseBranch'], 'test')
                heads = self.served_heads(alias)
                self.assertEqual(set(heads), {'refs/heads/main', 'refs/heads/work'} |
                                 {f'refs/heads/{name}' for name in reads}, 'master и test под своими именами не выдаются')
                self.assertEqual(heads['refs/heads/main'], heads['refs/heads/work'], 'новая work — от базы')
                guest = self.guest_clone(alias, branch='main')
                self.assertEqual((guest / 'app.txt').read_text(), 'test\n')
                self.assertTrue((guest / 'test-only.txt').is_file())
                socket_path = socket_path or self.start_writer()
                work = self.guest_clone(alias)
                self.commit(work, f'{alias}.txt', 'правка агента\n')
                base_before, master_before = self.tip('test'), self.tip('master')
                pushed = self.guest_push(alias, work, socket_path)
                self.assertEqual(pushed.returncode, 0, pushed.stderr)
                created = self.tip(branch)
                self.assertIsNotNone(created)
                self.assertEqual(self.git('-C', str(self.pilot), 'rev-parse', f'{created}^').strip(), base_before,
                                 'новая ветка записи создана от вершины test')
                self.assertEqual((self.tip('test'), self.tip('master')), (base_before, master_before))
                self.assertEqual(self.default_branch(), 'refs/heads/master', 'ветка по умолчанию не меняется')

    def test_switching_base_keeps_work_and_upstream_write_branch(self) -> None:
        socket_path: Path | None = None
        for mode, reads in self.MODES.items():
            with self.subTest(mode=mode):
                alias = 'snap' if not reads else 'hist'
                branch = self.PILOT_BRANCH + ('-hist' if reads else '')
                self.add_pilot(alias, reads, branch=branch)
                self.sync(alias)
                socket_path = socket_path or self.start_writer()
                guest = self.guest_clone(alias)
                self.commit(guest, f'{alias}.txt', 'правка агента\n')
                self.assertEqual(self.guest_push(alias, guest, socket_path).returncode, 0)
                self.sync(alias)
                work_before, upstream_before = self.served_heads(alias)['refs/heads/work'], self.tip(branch)
                self.settings('update', alias, request={'baseBranch': 'master'})
                self.assertTrue(self.listing()[alias]['syncRequired'])
                self.sync(alias)
                heads = self.served_heads(alias)
                self.assertEqual(heads['refs/heads/work'], work_before, 'work гостя сохраняет SHA')
                self.assertEqual(self.tip(branch), upstream_before, 'upstream ветки записи не переписан')
                self.assertEqual(self.upstream_file(self.served(alias), 'main', 'app.txt'), 'master\n')
                # Адрес шлюза стабилен; на стенде — путь текущей выдаваемой копии.
                self.git('-C', str(guest), 'fetch', '-q', str(self.served(alias)),
                         '+refs/heads/*:refs/remotes/origin/*')
                self.assertEqual(self.git('-C', str(guest), 'rev-parse', 'origin/work').strip(), work_before)
                self.assertEqual(self.git('-C', str(guest), 'show', 'origin/main:app.txt'), 'master\n')
                self.commit(guest, f'{alias}-2.txt', 'вторая правка\n')
                pushed = self.guest_push(alias, guest, socket_path)
                self.assertEqual(pushed.returncode, 0, pushed.stderr)
                self.assertEqual(self.git('-C', str(self.pilot), 'rev-parse', f'{self.tip(branch)}^').strip(),
                                 upstream_before, 'запись продолжает прежнюю ветку, без перебазирования')

    def test_explicit_base_is_pinned_and_absent_base_follows_default(self) -> None:
        self.add_pilot('pinned', base='master')
        self.add_pilot('plain', base=None, branch='agent/plain')
        self.sync()
        self.assertEqual(self.listing()['plain']['baseBranch'], '')
        for alias in ('pinned', 'plain'):
            self.assertEqual(self.upstream_file(self.served(alias), 'main', 'app.txt'), 'master\n')
        # Владелец меняет ветку по умолчанию upstream.
        self.git('-C', str(self.pilot), 'symbolic-ref', 'HEAD', 'refs/heads/test')
        self.sync()
        self.assertEqual(self.upstream_file(self.served('pinned'), 'main', 'app.txt'), 'master\n', 'явная база закреплена')
        self.assertEqual(self.upstream_file(self.served('plain'), 'main', 'app.txt'), 'test\n', 'без поля — как раньше')

    def test_write_targets_refused(self) -> None:
        for branch in ('test', 'main', 'master'):
            with self.subTest(config=branch):
                refused = self.add_pilot(f'bad-{branch}', branch=branch, check=False)
                self.assertNotEqual(refused.returncode, 0)
        refused = self.add_pilot('bad-read', reads={'release': 'release/1.0'}, branch='release/1.0', check=False)
        self.assertNotEqual(refused.returncode, 0)
        self.add_pilot()
        clash = self.settings('update', 'proj', request={'baseBranch': self.PILOT_BRANCH}, check=False)
        self.assertNotEqual(clash.returncode, 0)
        self.assertIn('не может совпадать с базовой', clash.stderr)
        self.sync('proj')
        socket_path = self.start_writer()
        guest = self.guest_clone('proj')
        self.commit(guest, 'attempt.txt', 'попытка\n')
        tips = {name: self.tip(name) for name in ('master', 'test', 'release/1.0', 'main')}
        for target in ('main', 'master', 'test', 'refs/heads/master', 'refs/heads/test', self.PILOT_BRANCH):
            with self.subTest(push=target):
                refused = self.push_to('proj', guest, socket_path, target)
                self.assertNotEqual(refused.returncode, 0)
                self.assertIn('только в ветку work', refused.stderr)
        self.assertEqual({name: self.tip(name) for name in tips}, tips)
        self.assertIsNone(self.tip(self.PILOT_BRANCH))
        # Движок тоже не открывает запись в базу, даже если настройку обошли.
        spec = importlib.util.spec_from_file_location('mirror_engine', self.project / 'v2/git-mirror.py')
        assert spec and spec.loader
        engine = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(engine)
        for settings in ({'baseBranch': 'test', 'writeBranch': 'test'},
                         {'readBranches': {'release': 'release/1.0'}, 'writeBranch': 'release/1.0'}):
            config = engine.parse_config({'repository': 'owner/pilot', 'token': GITHUB_TOKEN, 'write': True, **settings})
            self.assertIsNone(config['branch'])

    def test_missing_base_blocks_sync_without_head_fallback(self) -> None:
        self.add_pilot('absent', base='no-such-branch', branch='agent/absent')
        failed = self.sync('absent', check=False)
        self.assertNotEqual(failed.returncode, 0)
        row = self.listing()['absent']
        self.assertEqual((row['state'], row['reason'], row['served']), ('failed', 'branch', False))
        self.add_pilot()
        self.sync('proj')
        main = self.served_heads('proj')['refs/heads/main']
        self.git('-C', str(self.pilot), 'branch', '-D', 'test')
        self.assertNotEqual(self.sync('proj', check=False).returncode, 0)
        row = self.listing()['proj']
        self.assertEqual((row['state'], row['reason'], row['served'], row['writeOpen']), ('stale', 'branch', True, False))
        self.assertEqual(self.served_heads('proj')['refs/heads/main'], main, 'выдаётся прежняя копия test, не master')

    def test_projects_are_independent(self) -> None:
        self.add_pilot('front')
        self.add_pilot('back', base=None, branch='agent/back')
        self.sync()
        socket_path = self.start_writer()
        for alias, branch, parent in (('front', self.PILOT_BRANCH, 'test'), ('back', 'agent/back', 'master')):
            with self.subTest(alias=alias):
                parent_tip = self.tip(parent)
                guest = self.guest_clone(alias)
                self.commit(guest, f'{alias}.txt', f'{alias}\n')
                pushed = self.guest_push(alias, guest, socket_path)
                self.assertEqual(pushed.returncode, 0, pushed.stderr)
                self.assertEqual(self.git('-C', str(self.pilot), 'rev-parse', f'{self.tip(branch)}^').strip(), parent_tip)
        self.sync()
        self.assertIsNone(self.upstream_file(self.served('back'), 'work', 'front.txt'))
        self.assertIsNone(self.upstream_file(self.served('front'), 'work', 'back.txt'))
        self.assertEqual(self.upstream_file(self.served('back'), 'main', 'app.txt'), 'master\n')
        self.assertEqual(self.upstream_file(self.served('front'), 'main', 'app.txt'), 'test\n')

    def test_project_contacts_in_history_block_publication(self) -> None:
        contact = 'Fixture Person <fixture@private.invalid>'
        original = f'# authors = ["{contact}"]\n'
        self.owner_commit('test', {'pyproject.toml': original})
        self.owner_commit('test', {'pyproject.toml': 'authors = []\n'})
        self.add_pilot('hist', {'release': 'release/1.0'})
        blocked = self.sync('hist', check=False)
        self.assertNotEqual(blocked.returncode, 0, 'контакт в старой версии попал в зеркало')
        self.assertIn('аудит публикации не пройден', blocked.stderr)
        self.assertNotIn('hist', self.manifest())
        self.assertNotIn(contact, blocked.stdout + blocked.stderr)
        report = next((self.private / 'projects').glob('*/audit-candidate.json')).read_text()
        self.assertIn('pyproject-contact', report)
        self.assertNotIn(contact, report)
        self.settings('rules', 'hist', 'replace', request={'from': contact, 'to': 'Contributor'})
        self.sync('hist')
        guest = self.guest_clone('hist')
        history = self.git('-C', str(guest), 'log', '--all', '-p', '--', 'pyproject.toml')
        self.assertIn('Contributor', history)
        self.assertNotIn('Fixture Person', history)
        self.assertNotIn('fixture@', history)
        self.assertEqual(self.upstream_file(self.pilot, 'test~1', 'pyproject.toml'), original)

    def test_project_replacement_preserves_filter_and_upstream(self) -> None:
        contact = 'email = "fixture@private.invalid"'
        original = f'authors = [{{ {contact} }}]\n'
        self.owner_commit('test', {'pyproject.toml': original})
        self.add_pilot('hist', {'release': 'release/1.0'})
        self.settings('rules', 'hist', 'filter', request={'exclude': ['test-only.txt']})
        self.assertNotEqual(self.sync('hist', check=False).returncode, 0)
        for value in ('name = "Placeholder"', 'name = "Contributor"'):
            self.settings('rules', 'hist', 'replace', request={'from': contact, 'to': value})
        self.assertEqual(self.listing()['hist']['replacementCount'], 1)
        self.assertNotIn('fixture@', self.settings('list').stdout)
        self.sync('hist')
        view = self.served('hist')
        rejected = self.settings('rules', 'hist', 'replace', request={'from': contact, 'to': contact}, check=False)
        self.assertNotEqual(rejected.returncode, 0)
        self.assertNotIn('fixture@', rejected.stderr)
        self.assertEqual(self.served('hist'), view)
        self.sync('hist')
        guest = self.guest_clone('hist')
        self.assertFalse((guest / 'test-only.txt').exists())
        self.assertEqual((guest / 'pyproject.toml').read_text(), original.replace(contact, 'name = "Contributor"'))
        self.commit(guest, 'app.txt', 'работает\n')
        pushed = self.guest_push('hist', guest, self.start_writer())
        self.assertEqual(pushed.returncode, 0, pushed.stderr)
        self.assertEqual(self.upstream_file(self.pilot, self.PILOT_BRANCH, 'pyproject.toml'), original)
        self.assertEqual(self.upstream_file(self.pilot, self.PILOT_BRANCH, 'app.txt'), 'работает\n')

    def test_history_audit_covers_base(self) -> None:
        marker = 'https://git.corp-synth.test/x'
        rules = {'domains': ['corp-synth.test']}
        self.owner_commit('master', {'leak.txt': f'{marker}\n'})
        self.add_pilot('hist', {'release': 'release/1.0'})
        self.assertEqual(self.manage('vm-git-projects', 'rules', 'hist', 'audit', stdin=json.dumps(rules)).returncode, 0)
        self.sync('hist')
        self.assertIsNone(self.upstream_file(self.served('hist'), 'main', 'leak.txt'),
                          'маркер только в невыдаваемой master не мешает')
        self.owner_commit('test', {'leak.txt': f'{marker}\n'})
        self.owner_commit('test', {'leak.txt': 'убрано\n'})
        blocked = self.sync('hist', check=False)
        self.assertNotEqual(blocked.returncode, 0, 'старая версия файла в истории test блокирует выдачу')
        self.assertIn('аудит публикации не пройден', blocked.stderr)
        self.assertEqual(self.listing()['hist']['reason'], 'publish')


class WriteClaimTest(ProjectsStand):
    """Ветка upstream открыта для записи не более чем в одном проекте на хосте."""

    def add_in_parallel(self, requests: list[tuple[str, dict[str, object]]]) -> list[subprocess.CompletedProcess[str]]:
        token_file = self.work / 'token'
        token_file.write_text(GITHUB_TOKEN + '\n')
        processes = []
        for vm, request in requests:
            vm_state = self.state_root / vm
            if not vm_state.exists():
                vm_state.mkdir()
                (vm_state / 'resources').write_text('2 1024 8\n')
                (vm_state / 'upstream').write_text('http://127.0.0.1:1\n')
            command = f'exec 7<"{token_file}"; exec bash "{self.project}/v2/manage.sh" vm-git-projects add'
            processes.append(subprocess.Popen(
                ['bash', '-c', command], env={**self.env, 'VM': vm, 'GIT_TOKEN_FD': '7'},
                stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True))
        results = []
        for process, (_, request) in zip(processes, requests):
            stdout, stderr = process.communicate(json.dumps(request), timeout=120)
            results.append(subprocess.CompletedProcess(process.args, process.returncode, stdout, stderr))
        return results

    def test_parallel_changes_open_one_writer_per_branch(self) -> None:
        target = {'provider': 'github', 'repository': 'owner/alpha', 'write': True, 'writeBranch': 'agent/task'}
        results = self.add_in_parallel([(self.VM, {**target, 'alias': f'w{n}'}) for n in range(1, 9)])
        winners = [result for result in results if result.returncode == 0]
        self.assertEqual(len(winners), 1, [result.stderr for result in results])
        for result in results:
            if result.returncode:
                self.assertIn('уже открыта для записи', result.stderr)
            self.assertNotIn(GITHUB_TOKEN, result.stdout + result.stderr)

        other = self.add_in_parallel([('vm-08', {**target, 'alias': 'c1'})])[0]
        self.assertNotEqual(other.returncode, 0)
        self.assertIn(f'в ВМ {self.VM}', other.stderr)
        reader = self.add_in_parallel([('vm-08', {**target, 'alias': 'c2', 'write': False})])[0]
        self.assertEqual(reader.returncode, 0, reader.stderr)

        race = {**target, 'writeBranch': 'agent/race'}
        results = self.add_in_parallel([(vm, {**race, 'alias': f'r{vm[-1]}{n}'})
                                        for n in range(4) for vm in (self.VM, 'vm-08')])
        self.assertEqual(sum(result.returncode == 0 for result in results), 1,
                         'две ВМ параллельно не открывают запись в одну ветку')

    def test_publication_rechecks_claims_of_other_vms(self) -> None:
        self.add_two_projects()
        self.sync()
        socket_path = self.start_writer()
        # Каталог другой ВМ, созданный в обход проверок, закрывает публикацию.
        other = self.state_root / 'vm-08' / 'git'
        other.mkdir(parents=True)
        (other / 'repository.json').write_text(json.dumps({
            'repository': 'owner/alpha', 'token': GITHUB_TOKEN, 'write': True, 'writeBranch': 'agent/task'}))
        guest = self.guest_clone('p1')
        self.commit(guest, 'claimed.txt', 'ветка занята\n')
        denied = self.guest_push('p1', guest, socket_path)
        self.assertNotEqual(denied.returncode, 0)
        self.assertIsNone(self.upstream_file(self.alpha, 'agent/task', 'claimed.txt'))


class RulesTest(ProjectsStand):
    """Правила фильтрации и аудита действуют только в своём проекте."""

    def test_replacement_does_not_restore_missing_filter_or_change_another_project(self) -> None:
        self.add_two_projects()
        self.settings('rules', 'p1', 'replace', request={'from': 'альфа', 'to': 'проект'})
        self.sync()
        self.assertEqual(self.listing()['p2']['replacementCount'], 0)
        private = self.private / 'projects' / str(self.manifest()['p1']['store'])
        policy = private / 'filter-rules.json'
        policy.unlink()
        rejected = self.settings('rules', 'p1', 'replace', request={'from': 'проект', 'to': 'пример'}, check=False)
        self.assertNotEqual(rejected.returncode, 0)
        self.assertFalse(policy.exists())
        self.assertEqual(self.listing()['p1']['replacementCount'], -1)
        self.assertEqual(self.upstream_file(self.served('p2'), 'main', 'beta.txt'), 'бета\n')

    def test_filter_and_audit_rules_are_per_project(self) -> None:
        self.upstream_commit(self.alpha, {'secret.txt': 'внутреннее\n', 'config.txt': 'host=intra.corp.example\n'},
                             ('main', 'agent/task'))
        self.add_two_projects()
        self.settings('rules', 'p1', 'filter', request={
            'exclude': ['secret.txt'], 'replace': [{'from': 'intra.corp.example', 'to': 'host.invalid'}]})
        self.settings('rules', 'p1', 'audit', request={'markers': ['NO-EXPORT']})
        bad = self.manage('vm-git-projects', 'rules', 'p2', 'filter', stdin='{"exclude": "x"}')
        self.assertNotEqual(bad.returncode, 0, 'некорректные правила отклоняются')
        self.sync()
        first, second = self.guest_clone('p1'), self.guest_clone('p2')
        self.assertFalse((first / 'secret.txt').exists())
        self.assertEqual((first / 'config.txt').read_text(), 'host=host.invalid\n')
        self.assertEqual((second / 'beta.txt').read_text(), 'бета\n')
        p2_private = self.private / 'projects' / str(self.manifest()['p2']['store'])
        self.assertFalse((p2_private / 'filter-rules.json').exists() or (p2_private / 'audit-rules.json').exists())

        socket_path = self.start_writer()
        self.commit(first, 'note.txt', 'NO-EXPORT\n')
        blocked = self.guest_push('p1', first, socket_path)
        self.assertNotEqual(blocked.returncode, 0, 'аудит p1 задерживает маркер')
        self.assertIsNone(self.upstream_file(self.alpha, 'agent/task', 'note.txt'))
        self.commit(second, 'note.txt', 'NO-EXPORT\n')
        accepted = self.guest_push('p2', second, socket_path)
        self.assertEqual(accepted.returncode, 0, accepted.stderr)
        self.assertEqual(self.upstream_file(self.beta, 'agent/task', 'note.txt'), 'NO-EXPORT\n')

        self.git('-C', str(first), 'reset', '-q', '--hard', 'HEAD~1')
        self.commit(first, 'config.txt', 'host=changed\n')
        filtered = self.guest_push('p1', first, socket_path)
        self.assertNotEqual(filtered.returncode, 0, 'отфильтрованный файл не меняется')
        self.git('-C', str(first), 'reset', '-q', '--hard', 'HEAD~1')
        self.commit(first, 'secret.txt', 'подмена\n')
        excluded = self.guest_push('p1', first, socket_path)
        self.assertNotEqual(excluded.returncode, 0, 'исключённый путь не создаётся')
        self.assertEqual(self.upstream_file(self.alpha, 'agent/task', 'secret.txt'), 'внутреннее\n')

        # Аудит снимка: маркер в upstream не попадает к гостю, остаётся прежняя копия.
        view = self.served('p1')
        self.upstream_commit(self.alpha, {'leak.txt': 'NO-EXPORT\n'})
        failed = self.sync('p1', check=False)
        self.assertNotEqual(failed.returncode, 0)
        row = self.listing()['p1']
        self.assertEqual((row['state'], row['reason'], row['served'], row['writeOpen']), ('stale', 'publish', True, False))
        self.assertEqual(self.served('p1'), view)


GH_TOKEN = 'fixture_forge_frontend_0303'
GL_TOKEN = 'fixture-forge-backend-token-0404'
GL_OTHER_TOKEN = 'fixture-forge-other-token-0505'


class ForgeProjectsTest(ProjectsStand):
    """Пилотная схема: два проекта на подставных GitHub и GitLab по HTTPS."""

    TOKENS = (GITHUB_TOKEN, GITLAB_TOKEN, GH_TOKEN, GL_TOKEN, GL_OTHER_TOKEN)

    def setUp(self) -> None:
        super().setUp()
        owner_env = {**self.env, **OWNER}
        self.gh = FakeForge(self.work, 'gh')
        self.addCleanup(self.gh.close)
        self.gl = FakeForge(self.work, 'gl')
        self.addCleanup(self.gl.close)
        self.front = self.gh.repository('owner/web-ui', {GH_TOKEN}, set(), owner_env, {
            'web.txt': 'фронт\n', '.github/CODEOWNERS': '* @ivan-petrov\n'}, ('agent/pilot',))
        self.back = self.gl.repository('group/core-api', {GL_TOKEN}, {GL_TOKEN}, owner_env, {
            'api.txt': 'бэк\n', '.gitlab-ci.yml': 'deploy: {}\n'}, ('agent/pilot',))
        self.gl.repository('group/neighbour', {GL_OTHER_TOKEN}, {GL_OTHER_TOKEN}, owner_env, {'n.txt': 'n\n'})
        self.remotes.write_text(f'https://github.com/ {self.gh.base}/\n{GITLAB_ORIGIN}/ {self.gl.base}/\n')

    def add_pilot(self, with_ca: bool = True) -> None:
        self.settings('add', request={'alias': 'frontend', 'provider': 'github', 'repository': 'owner/web-ui',
                                      'write': False}, token=GH_TOKEN)
        self.settings('add', request={'alias': 'backend', 'provider': 'gitlab', 'origin': GITLAB_ORIGIN,
                                      'repository': 'group/core-api', 'write': False}, token=GL_TOKEN)
        if with_ca:
            self.set_ca('frontend', self.gh.authority.ca_pem)
            self.set_ca('backend', self.gl.authority.ca_pem)

    def forge_file(self, bare: Path, branch: str, name: str) -> str | None:
        return self.upstream_file(bare, branch, name)

    def assert_guest_clean(self, alias: str) -> None:
        clean = self.served(alias)
        dump = subprocess.run(['git', '-C', str(clean), 'cat-file', '--batch-all-objects', '--batch'],
                              env=self.env, capture_output=True).stdout
        for secret in (*self.TOKENS, 'owner/web-ui', 'group/core-api', 'ivan-petrov', 'Ivan Petrov',
                       'localhost:', 'gitlab.fixture-9d2a', 'Внутреннее сообщение'):
            self.assertNotIn(secret.encode(), dump, secret)

    def test_tls_is_strict_and_each_project_has_own_ca_and_token(self) -> None:
        self.add_pilot(with_ca=False)
        failed = self.sync(check=False)
        self.assertNotEqual(failed.returncode, 0)
        for alias, row in self.listing().items():
            self.assertEqual((row['state'], row['reason'], row['served']), ('failed', 'tls', False), alias)
        self.assertEqual(self.manifest(), {})
        self.assertEqual(self.gh.requests + self.gl.requests, [], 'без доверия к CA запрос не уходит')

        self.set_ca('frontend', self.gl.authority.ca_pem)
        self.set_ca('backend', self.gh.authority.ca_pem)
        self.sync(check=False)
        self.assertEqual({row['reason'] for row in self.listing().values()}, {'tls'}, 'чужой CA не подходит')
        self.assertEqual(self.gh.requests + self.gl.requests, [])

        self.set_ca('frontend', self.gh.authority.ca_pem)
        self.set_ca('backend', self.gl.authority.ca_pem)
        self.sync()
        manifest = self.manifest()
        self.assertEqual(sorted(manifest), ['backend', 'frontend'])
        self.assertFalse(manifest['backend']['write'] or manifest['frontend']['write'], 'первый этап — чтение')
        self.assertEqual(self.gh.used_tokens('owner/web-ui'), {GH_TOKEN})
        self.assertEqual(self.gl.used_tokens('group/core-api'), {GL_TOKEN})
        self.assertEqual({repository for repository, *_ in self.gl.requests}, {'group/core-api'})
        self.assertNotIn(GL_TOKEN, {token for _, token, *_ in self.gh.requests})
        front, back = self.guest_clone('frontend', branch='main'), self.guest_clone('backend', branch='main')
        self.assertEqual(sorted(p.name for p in front.iterdir() if p.name != '.git'), ['web.txt'])
        self.assertEqual(sorted(p.name for p in back.iterdir() if p.name != '.git'), ['api.txt'])
        for alias in ('frontend', 'backend'):
            self.assert_guest_clean(alias)
        rows = self.listing()
        self.assertTrue(rows['frontend']['ca'] and rows['backend']['ca'])
        public = (self.public / 'projects.json').read_text()
        for secret in (*self.TOKENS, 'web-ui', 'core-api', 'BEGIN CERTIFICATE'):
            self.assertNotIn(secret, public)

        pem_key = 'PRIVATE ' + 'KEY'
        key = self.manage('vm-git-projects', 'ca', 'frontend', 'set',
                          stdin=f'-----BEGIN {pem_key}-----\nAAAA\n-----END {pem_key}-----\n')
        self.assertNotEqual(key.returncode, 0, 'ключи вместо CA не принимаются')
        self.set_ca('frontend', None)
        self.assertEqual(sorted(self.manifest()), ['backend'], 'смена доверия снимает выдачу до синхронизации')
        self.sync('frontend', check=False)
        self.assertEqual(self.listing()['frontend']['reason'], 'tls')
        self.assertEqual(sorted(self.manifest()), ['backend'])

    def test_write_is_bound_to_project_branch_and_provider_acl(self) -> None:
        self.add_pilot()
        self.sync()
        self.settings('update', 'backend', request={'write': True, 'writeBranch': 'agent/pilot'})
        self.assertEqual(sorted(self.manifest()), ['frontend'], 'запись открывается только после синхронизации')
        self.sync('backend')
        manifest = self.manifest()
        self.assertTrue(manifest['backend']['write'])
        self.assertFalse(manifest['frontend']['write'])

        socket_path = self.start_writer()
        guest = self.guest_clone('backend')
        self.commit(guest, 'from-agent.txt', 'изменение агента\n')
        pushed = self.guest_push('backend', guest, socket_path)
        self.assertEqual(pushed.returncode, 0, pushed.stderr)
        self.assertEqual(self.forge_file(self.back, 'agent/pilot', 'from-agent.txt'), 'изменение агента\n')
        self.assertIsNone(self.forge_file(self.back, 'main', 'from-agent.txt'), 'main не меняется')
        self.assertEqual(self.gl.used_tokens('group/core-api', writing=True), {GL_TOKEN})
        self.assertFalse(any(writing for _, _, writing, _ in self.gh.requests), 'во frontend ничего не пишется')
        self.assertEqual(self.gl.used_tokens('group/neighbour'), set(), 'соседний репозиторий не затронут')

        front = self.guest_clone('frontend', branch='main')
        self.commit(front, 'front.txt', 'попытка\n')
        self.assertNotEqual(self.guest_push('frontend', front, socket_path).returncode, 0)
        self.commit(guest, 'cross.txt', 'чужой проект\n')
        crossed = self.guest_push('backend', guest, socket_path, claimed='frontend')
        self.assertNotEqual(crossed.returncode, 0)
        self.assertFalse(any(writing for _, _, writing, _ in self.gh.requests))
        self.assertIsNone(self.forge_file(self.front, 'agent/pilot', 'cross.txt'))

        # Права провайдера: защищённая ветка и токен без записи. Это отказ
        # записи, а не отзыв: проект продолжает выдаваться.
        self.gl.protect(self.back, 'agent/pilot')
        self.commit(guest, 'protected.txt', 'защищённая ветка\n')
        protected = self.guest_push('backend', guest, socket_path)
        self.assertNotEqual(protected.returncode, 0)
        self.assertIsNone(self.forge_file(self.back, 'agent/pilot', 'protected.txt'))
        self.gl.unprotect(self.back)
        self.gl.access['group/core-api'].write.clear()
        self.gl.access['group/core-api'].read.add(GL_TOKEN)
        no_write = self.guest_push('backend', guest, socket_path)
        self.assertNotEqual(no_write.returncode, 0)
        row = self.listing()['backend']
        self.assertEqual((row['state'], row['served']), ('ok', True))
        self.assertIsNone(self.forge_file(self.back, 'agent/pilot', 'protected.txt'))
        for result in (pushed, crossed, protected, no_write):
            for secret in (*self.TOKENS, 'core-api', 'localhost'):
                self.assertNotIn(secret, result.stderr)

    def test_temporary_failure_and_confirmed_revocation(self) -> None:
        self.add_pilot()
        self.sync()
        for mode, count in (('error', 0), ('deny', 1)):
            self.gl.set_mode(mode, count)
            self.assertNotEqual(self.sync('backend', check=False).returncode, 0)
            row = self.listing()['backend']
            self.assertEqual((row['state'], row['reason'], row['served']), ('stale', 'network', True), mode)
        self.gl.set_mode('ok')
        self.sync('backend')

        self.gl.access['group/core-api'].read.clear()
        self.gl.access['group/core-api'].write.clear()
        revoked = self.sync(check=False)
        self.assertIn('backend снят с выдачи', revoked.stderr)
        self.assertIn('frontend обновлён', revoked.stdout)
        row = self.listing()['backend']
        self.assertEqual((row['state'], row['reason'], row['served']), ('revoked', 'denied', False))
        self.assertEqual(sorted(self.manifest()), ['frontend'])

        self.gl.access['group/core-api'].read.add(GL_TOKEN)
        self.gl.set_mode('error')
        self.sync('backend', check=False)
        row = self.listing()['backend']
        self.assertEqual((row['state'], row['reason'], row['served']), ('revoked', 'denied', False),
                         'временный сбой не возвращает выдачу')
        self.gl.set_mode('ok')
        self.sync('backend')
        self.assertEqual(sorted(self.manifest()), ['backend', 'frontend'])

    def test_hung_upstream_does_not_block_other_project(self) -> None:
        self.add_pilot()
        self.sync()
        self.settings('update', 'backend', request={'write': True, 'writeBranch': 'agent/pilot'})
        self.gh.access['owner/web-ui'].write.add(GH_TOKEN)
        self.settings('update', 'frontend', request={'write': True, 'writeBranch': 'agent/pilot'})
        self.sync()

        self.gh.set_mode('hang')
        started = time.monotonic()
        result = self.sync(check=False, extra={'GIT_HOST_SYNC_TIMEOUT': '5'})
        elapsed = time.monotonic() - started
        self.assertNotEqual(result.returncode, 0)
        self.assertIn('backend обновлён', result.stdout)
        self.assertLess(elapsed, 40)
        row = self.listing()['frontend']
        self.assertEqual((row['state'], row['reason'], row['served'], row['writeOpen']),
                         ('stale', 'timeout', True, False))
        self.gh.set_mode('ok')
        self.sync('frontend')

        # Публикация в зависший upstream не задерживает публикацию в другой проект.
        socket_path = self.start_writer()
        front, back = self.guest_clone('frontend'), self.guest_clone('backend')
        self.commit(front, 'slow.txt', 'медленно\n')
        self.commit(back, 'fast.txt', 'быстро\n')
        self.gh.set_mode('hang')
        before = len(self.gh.requests)
        slow: dict[str, subprocess.CompletedProcess[str]] = {}
        thread = threading.Thread(target=lambda: slow.setdefault('result', self.guest_push('frontend', front,
                                                                                            socket_path)))
        thread.start()
        deadline = time.monotonic() + 60
        while len(self.gh.requests) == before and time.monotonic() < deadline:
            time.sleep(0.1)
        self.assertGreater(len(self.gh.requests), before, 'публикация во frontend дошла до upstream')
        fast = self.guest_push('backend', back, socket_path)
        self.assertEqual(fast.returncode, 0, fast.stderr)
        self.assertTrue(thread.is_alive(), 'публикация во frontend ещё ждёт upstream')
        self.gh.set_mode('ok')
        thread.join(120)
        self.assertFalse(thread.is_alive())
        self.assertEqual(self.forge_file(self.back, 'agent/pilot', 'fast.txt'), 'быстро\n')


if __name__ == '__main__':
    unittest.main()
