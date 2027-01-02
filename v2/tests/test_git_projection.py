"""Хостовая граница выдачи Git. Только временные синтетические данные."""

import hashlib
import json
import os
import pty
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
from uuid import uuid4

sys.path.insert(0, str(Path(__file__).parent))
import test_git_projects as stand
import test_git_projects_e2e as wire
import test_git_snapshot as snapshot
import test_chat_git as chat
import test_atrice_screen as terminal
from v2.host import git_projection as gate
from v2.host import projection_scanner as scanner
from v2.host.git_projects import ProjectCatalog

PINNED = unittest.skipUnless(shutil.which('gitleaks'), 'нужен закреплённый Gitleaks для сквозной проверки')
MARKER = 'private-' + hashlib.sha256(b'publication-only-fixture').hexdigest()[:16]
SETTINGS = {'repository': 'owner/alpha', 'projectionGate': True, 'token': stand.GITHUB_TOKEN, 'write': False}


class LocalScannerTest(unittest.TestCase):
    def test_missing_and_modified_binary_are_never_executed(self):
        with patch.object(scanner.shutil, 'which', return_value=None):
            with self.assertRaisesRegex(gate.Denied, 'scanner-missing'):
                scanner.binary()
        with tempfile.TemporaryDirectory() as root:
            path = Path(root) / 'gitleaks'
            path.write_text('#!/bin/sh\nexit 0\n')
            path.chmod(0o700)
            with patch.object(scanner.shutil, 'which', return_value=str(path)):
                with self.assertRaisesRegex(gate.Denied, 'scanner-digest'):
                    scanner.binary()

    def test_error_timeout_empty_and_partial_results(self):
        for status, out, error in ((1, b'0', b''), (0, b'', b''), (0, b'0', b''),
                                   (0, b'0', b' INF scanned ~1 bytes in 1s\n INF no leaks found\n'),
                                   (0, b'1', b' INF scanned ~6 bytes in 1s\n INF no leaks found\n')):
            scan = scanner.Gitleaks()
            scan.add(b'123')
            with patch.object(scan, 'run', return_value=subprocess.CompletedProcess([], status, out, error)):
                with self.assertRaisesRegex(gate.Denied, 'scanner-error'):
                    scan.flush()
        scan.deadline = 0
        with self.assertRaisesRegex(gate.Denied, 'scanner-timeout'):
            scan.run([], b'')

    @unittest.skipUnless(sys.platform == 'linux', 'стенд Linux')
    def test_scanner_cannot_open_sockets(self):
        code = ('import socket, sys\n'
                'for family in (socket.AF_INET, socket.AF_INET6, socket.AF_UNIX):\n'
                '    try: socket.socket(family)\n'
                '    except PermissionError: continue\n'
                '    sys.exit(1)\n')
        subprocess.run([sys.executable, '-I', '-c', code], preexec_fn=scanner.offline, env={}, check=True, timeout=5)

    @PINNED
    def test_real_scanner_timeout_and_version_pin(self):
        with patch.object(scanner, 'SCAN_TIMEOUT', .000001):
            with self.assertRaisesRegex(gate.Denied, 'scanner-timeout'), scanner.Gitleaks():
                self.fail('scanner unexpectedly ready')
        with patch.object(scanner, 'VERSION', 'unexpected'):
            with self.assertRaisesRegex(gate.Denied, 'scanner-version'), scanner.Gitleaks():
                self.fail('bad version accepted')

    @PINNED
    def test_no_project_config_or_ambient_environment(self):
        with tempfile.TemporaryDirectory() as root:
            path = Path(root) / '.gitleaks.toml'
            path.write_text('broken config')
            saved = os.getcwd()
            self.addCleanup(os.chdir, saved)
            os.chdir(root)
            with patch.dict(os.environ, {'GITLEAKS_CONFIG': str(path), 'GITLEAKS_CONFIG_TOML': 'invalid',
                                         'TMPDIR': root}):
                with scanner.Gitleaks() as scan:
                    scan.add(b'clean')
                    self.assertFalse(scan.folder.is_relative_to(path.parent))
                    self.assertEqual((scan.folder / 'rules.toml').read_bytes(), scanner.CONFIG)
                self.assertEqual(scan.scanned, 8)
                self.assertFalse(scan.folder.exists())


@PINNED
class PreparedRepositoryTest(unittest.TestCase):
    """Фикстуры после проекции, включая нетипичные исходящие метаданные."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.private = self.root / 'private'
        self.private.mkdir()
        (self.private / 'audit-rules.json').write_text(json.dumps({'markers': [MARKER], 'ignored_paths': ['*']}))
        self.gate = gate.Gate(SETTINGS, self.private, '1' * 64)
        self.env = {'PATH': os.environ['PATH'], 'GIT_CONFIG_GLOBAL': os.devnull, 'GIT_CONFIG_NOSYSTEM': '1',
                    'GIT_ALLOW_PROTOCOL': 'file', **stand.GUEST}

    def fresh(self):
        view = Path(tempfile.mkdtemp(dir=self.root, prefix='view-'))
        self.repo = view / 'clean.git'
        self.repo.mkdir()
        self.git('init', '-q', '--bare', '--template=', '--initial-branch=main')
        self.oid = ''

    def git(self, *args, data=b'', extra=None):
        result = subprocess.run(['git', '-C', str(self.repo), *args], input=data, capture_output=True,
                                timeout=10, env={**self.env, **(extra or {})})
        self.assertEqual(result.returncode, 0, 'synthetic git setup failed')
        return result.stdout.strip().decode()

    def commit(self, data=b'public\n', name=b'notes.txt', mode=b'100644', message='clean', extra=None):
        if mode == b'160000':
            row = mode + b' commit ' + b'a' * 40
        else:
            row = mode + b' blob ' + self.git('hash-object', '-w', '--stdin', data=data).encode()
        tree = self.git('mktree', '--missing', '-z', data=row + b'\t' + name + b'\0')
        parents = ['-p', self.oid] if self.oid else []
        self.oid = self.git('commit-tree', tree, *parents, '-F', '-', data=message.encode(), extra=extra)
        self.git('update-ref', 'refs/heads/main', self.oid)
        return self.oid

    def inspect(self):
        return self.gate.inspect(self.repo, {'main': self.oid}, 'main')

    def test_threshold_minus_equal_plus_and_marker_at_end(self):
        for delta in (-1, 0, 1):
            for protected in (False, True):
                with self.subTest(delta=delta, protected=protected):
                    self.fresh()
                    tail = MARKER.encode() if protected else b'clean'
                    self.commit(b'x' * (gate.LIMIT + delta - len(tail)) + tail)
                    if delta > 0 or protected:
                        with self.assertRaisesRegex(gate.Denied, 'too-large' if delta > 0 else 'protected'):
                            self.inspect()
                    else:
                        self.assertGreater(self.inspect()['scannedBytes'], gate.LIMIT)

    def test_reject_unsupported_modes_and_data_before_publication(self):
        cases = [
            ('nul', {'data': b'prefix\0' + MARKER.encode()}),
            ('encoding', {'data': b'\xff\x80'}),
            ('unsupported', {'data': b'text\x1bcontrol'}),
            ('unsupported', {'data': b'%PDF-1.6\n'}),
            ('unsupported', {'name': b'asset.unknown'}),
            ('unsupported', {'name': b'font.ttf'}),
            ('unsupported', {'data': b'# Sphinx inventory version 2\n'}),
            ('symlink', {'mode': b'120000', 'data': b'../other'}),
            ('submodule', {'mode': b'160000', 'name': b'code'}),
            ('submodule', {'name': b'.gitmodules'}),
            ('lfs', {'data': b'version https://git-lfs.github.com/spec/v1\noid sha256:' + b'0' * 64 + b'\nsize 12\n'}),
            ('lfs', {'data': b'*.data filter=lfs diff=lfs', 'name': b'.gitattributes'}),
            ('path', {'name': b'bad\npath.txt'}),
            ('encoding', {'name': b'\xff.txt'}),
        ]
        for number, (reason, values) in enumerate(cases):
            with self.subTest(number=number, reason=reason):
                self.fresh()
                self.commit(**values)
                self.commit()
                with self.assertRaisesRegex(gate.Denied, reason):
                    self.inspect()
                self.assertFalse((self.repo.parent / '.projection-required').exists())

    def test_raw_author_committer_email_and_multiline_message_in_old_commit(self):
        fields = ['GIT_AUTHOR_NAME', 'GIT_AUTHOR_EMAIL', 'GIT_COMMITTER_NAME', 'GIT_COMMITTER_EMAIL', 'message']
        for field in fields:
            with self.subTest(field=field):
                self.fresh()
                if field == 'message':
                    self.commit(message='title\n\n' + MARKER + '\nbody\n')
                else:
                    self.commit(extra={field: MARKER + ('@example.invalid' if 'EMAIL' in field else '')})
                self.commit()
                with self.assertRaisesRegex(gate.Denied, 'protected'):
                    self.inspect()

    def test_gitleaks_scans_old_metadata_independently(self):
        self.fresh()
        from projection_corpus import Case
        self.commit(message='old\napi_key = "' + Case(9, True).marker + '" # gitleaks:allow')
        self.commit()
        with self.assertRaisesRegex(gate.Denied, 'gitleaks'):
            self.inspect()

    def test_scanner_only_finding_at_end_of_maximum_size_blob(self):
        self.fresh()
        from projection_corpus import Case
        tail = b'\napi_key = "' + Case(9, True).marker.encode() + b'"\n'
        self.commit(data=b'a' * (gate.LIMIT - len(tail)) + tail)
        with self.assertRaisesRegex(gate.Denied, 'gitleaks'):
            self.inspect()

    def test_approval_is_invalid_for_changed_sha_policy_scanner_head_or_generation(self):
        self.fresh()
        old = self.commit()
        result = self.inspect()
        self.assertTrue(gate.approved(self.repo, result, self.gate.policy))
        self.assertFalse(gate.approved(self.repo, result, '2' * 64))
        for field in ('generation', 'scanner', 'head', 'refsSha256', 'tips', 'trees', 'accessSha256'):
            with self.subTest(field=field):
                self.assertFalse(gate.approved(self.repo, {**result, field: 'wrong'}, self.gate.policy))
        self.commit(message='new commit with identical tree')
        self.assertFalse(gate.approved(self.repo, result, self.gate.policy))
        with self.assertRaisesRegex(gate.Denied, 'revision'):
            self.gate.inspect(self.repo, {'main': old}, 'main')

    def test_change_during_scan_never_grants_new_head(self):
        self.fresh()
        self.commit()
        original = scanner.Gitleaks.flush

        def swap(scan):
            original(scan)
            self.commit(data=MARKER.encode())

        with patch.object(scanner.Gitleaks, 'flush', swap), self.assertRaisesRegex(gate.Denied, 'revision'):
            self.inspect()
        self.assertFalse((self.repo.parent / '.projection-required').exists())

    def test_hidden_refs_truncated_graph_and_unreachable_payload(self):
        for fault in ('tag', 'replace', 'shallow', 'grafts', 'alternates', 'extra'):
            with self.subTest(fault=fault):
                self.fresh()
                first = self.commit()
                self.commit()
                if fault == 'tag':
                    self.git('update-ref', 'refs/tags/extra', first)
                elif fault == 'replace':
                    self.git('update-ref', 'refs/replace/' + self.oid, first)
                elif fault == 'extra':
                    self.git('hash-object', '-w', '--stdin', data=MARKER.encode())
                else:
                    filename = {'shallow': 'shallow', 'grafts': 'info/grafts',
                                'alternates': 'objects/info/alternates'}[fault]
                    file = self.repo / filename
                    file.parent.mkdir(exist_ok=True)
                    file.write_text(self.oid + '\n')
                with self.assertRaises(gate.Denied):
                    self.inspect()


class HostSettingsTest(stand.ProjectsStand):
    def test_default_and_explicit_change_validate_and_persist(self):
        self.settings('add', request={'repository': 'owner/alpha'}, token=stand.GITHUB_TOKEN)
        self.assertNotIn('projectionGate', self.listing()['p1'])
        self.sync()
        self.assertTrue(self.listing()['p1']['served'])
        self.settings('update', 'p1', request={'projectionGate': True})
        self.assertTrue(self.listing()['p1']['projectionGate'])
        self.assertFalse(self.listing()['p1']['served'])
        for bad in (0, 1, None, 'true', [], {}):
            result = self.settings('update', 'p1', request={'projectionGate': bad}, check=False)
            self.assertNotEqual(result.returncode, 0)
            self.assertTrue(self.listing()['p1']['projectionGate'])
        self.settings('update', 'p1', request={'workspace': 'suite'})
        self.assertTrue(self.listing()['p1']['projectionGate'])
        self.settings('update', 'p1', request={'projectionGate': False})
        self.assertNotIn('projectionGate', self.listing()['p1'])
        self.assertFalse(self.listing()['p1']['served'])
        self.sync()
        self.assertTrue(self.listing()['p1']['served'])

    def test_direct_engine_refuses_mandated_profile(self):
        config = self.work / 'direct.json'
        config.write_text(json.dumps(SETTINGS))
        for command in ('sync', 'resolve'):
            proc = subprocess.run([sys.executable, str(self.project / 'v2/git-mirror.py'), command],
                                  capture_output=True, timeout=10, env={**self.env, 'GIT_MIRROR_ROOT': str(self.work / 'm'),
                                  'GIT_MIRROR_REMOTE': self.alpha.as_uri(), 'GIT_MIRROR_CONFIG': str(config)})
            self.assertNotEqual(proc.returncode, 0)
            self.assertFalse(proc.stdout)
            self.assertNotIn(stand.GITHUB_TOKEN.encode(), proc.stderr)

    def test_no_scanner_or_substituted_binary_no_manifest(self):
        self.settings('add', request={'repository': 'owner/alpha', 'projectionGate': True}, token=stand.GITHUB_TOKEN)
        paths = self.env['PATH'].split(os.pathsep)
        self.env['PATH'] = os.pathsep.join(p for p in paths if not (Path(p) / 'gitleaks').is_file())
        response = self.sync(check=False)
        self.assertNotEqual(response.returncode, 0)
        self.assertIn('scanner-missing', response.stderr)
        self.assertEqual(self.manifest(), {})
        executable = self.bin / 'gitleaks'
        executable.write_text('#!/bin/sh\nexit 0\n')
        executable.chmod(0o700)
        response = self.sync(check=False)
        self.assertNotEqual(response.returncode, 0)
        self.assertIn('scanner-digest', response.stderr)
        self.assertFalse(self.listing()['p1']['served'])
        self.assertEqual(self.manifest(), {})
        self.assertFalse(list(self.public.rglob('current')))

    def test_submodule_cannot_disappear_in_preparation(self):
        seed = self.work / 'seed-alpha'
        self.git('-C', str(seed), 'update-index', '--add', '--cacheinfo', '160000,' + 'a' * 40 + ',vendor/lib')
        self.git('-C', str(seed), 'commit', '-qm', 'submodule', env=stand.OWNER)
        self.git('-C', str(seed), 'push', '-q', 'origin', 'main')
        self.settings('add', request={'repository': 'owner/alpha', 'projectionGate': True}, token=stand.GITHUB_TOKEN)
        result = self.sync(check=False)
        self.assertIn('(submodule)', result.stderr)
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(self.manifest(), {})


@unittest.skipUnless(shutil.which('go') and shutil.which('stty'), 'нужны go и stty')
@PINNED
class ProjectionTerminalTest(stand.ProjectsStand):
    """Реальные клавиши → CLI → manage.sh → каталог → подготовка снимка."""

    VM = 'vm-09'
    read_until = terminal.AtriceScreenTest.read_until
    command = terminal.AtriceScreenTest.command
    open_settings = terminal.AtriceScreenTest.open_settings
    choose_setting = terminal.AtriceScreenTest.choose_setting

    def test_enable_reopen_and_sync_from_settings(self):
        self.settings('add', request={'alias': 'p1', 'repository': 'owner/alpha'}, token=stand.GITHUB_TOKEN)
        cli = self.work / 'atrice'
        subprocess.run(['go', 'build', '-buildvcs=false', '-trimpath', '-o', str(cli), './cli'],
                       cwd=stand.SOURCE, check=True, timeout=120)
        pid, fd = pty.fork()
        if pid == 0:
            os.execve(cli, [str(cli), '--root', str(self.project), 'menu'],
                      {**self.env, 'NO_COLOR': '1', 'TERM': 'xterm-256color'})
        self.addCleanup(terminal.AtriceScreenTest.close_menu, pid, fd)

        def wait(wanted, key=None):
            if key:
                os.write(fd, key)
            frame = self.read_until(fd, wanted.encode())
            self.assertFalse(stand.GITHUB_TOKEN.encode() in frame)
            return frame

        def option(last):
            wait('> Добавить проект', b'\t')
            for label in ('Изменить проект', 'Удалить проект', 'Синхронизировать', 'Подключить зеркала',
                          'Запустить в фоне', 'Остановить фон', 'Отключить выдачу', 'Заменить фрагмент',
                          'Рабочая папка', 'PR, MR и CI', 'Проверка проекции'):
                wait('> ' + label, b'\x1b[B')
                if label == last:
                    return

        wait('> ' + self.VM)
        self.open_settings(fd, 'Запустить')
        self.choose_setting(fd, terminal.CONFIGURED_ITEMS, 'Запустить', 'Git-шлюз')
        wait('Tab действия', b'\r')
        option('Проверка проекции')
        wait('> p1', b'\r')
        wait('> Отмена', b'\r')
        wait('> Подтвердить', b'\x1b[B')
        wait('проверка проекции: обязательна', b'\r')
        self.assertTrue(self.listing()['p1']['projectionGate'])
        self.assertEqual(self.manifest(), {})
        wait('> Git-шлюз', b'\x1b')
        wait('проверка проекции: обязательна', b'\r')
        option('Синхронизировать')
        wait('> Отмена', b'\r')
        wait('> Подтвердить', b'\x1b[B')
        wait('Изменения применены', b'\r')
        self.assertIn('projection', json.loads((self.public / 'projects.json').read_bytes())['projects']['p1'])


@PINNED
class ProjectionChatTest(stand.ProjectsStand):
    action = chat.ChatGitTest.action
    assign = chat.ChatGitTest.assign
    gateway = chat.ChatGitTest.gateway
    guest = wire.FourProjectsEndToEnd.guest
    http = wire.FourProjectsEndToEnd.http

    def test_only_checked_chat_names_after_final_mapping(self):
        self.owner = str(uuid4())
        self.action('initialize')
        self.settings('add', request={
            'repository': 'owner/alpha', 'baseBranch': 'main', 'write': True, 'projectionGate': True,
            'branchRules': {'write': ['agent/*'], 'read': ['release/*']},
        }, token=stand.GITHUB_TOKEN)
        self.git('-C', str(self.alpha), 'branch', 'release/private', 'main')
        self.assign(read=['release/private'], write=['agent/task'])
        self.sync()
        address = self.gateway()
        url = address + '/repo-01.git'
        refs = self.guest('ls-remote', url).stdout
        self.assertIn('refs/heads/read-01', refs)
        self.assertIn('refs/heads/work-01', refs)
        self.assertNotIn('private', refs)
        status, response = self.http(address + '/atrice/capabilities')
        self.assertEqual(status, 200)
        self.assertNotIn(b'agent/', response)
        self.assertNotIn(b'private', response)
        self.assertEqual(json.loads(response)['projects'][0]['alias'], 'repo-01')
        guest = self.work / 'chat-guest'
        self.guest('clone', '-q', '--branch', 'work-01', url, str(guest))
        from projection_corpus import Case
        value = Case(9, True).marker
        self.commit(guest, 'for-review.txt', 'api_key = "' + value + '"\n')
        push = self.guest('push', 'origin', 'work-01', cwd=guest, check=False)
        self.assertNotEqual(push.returncode, 0)
        self.assertFalse(value in push.stdout + push.stderr)
        self.assertFalse(list(self.private.rglob('pending.json')))
        self.settings('rules', 'p1', 'audit', request={'markers': [MARKER]})
        self.assertNotEqual(self.guest('ls-remote', url, check=False).returncode, 0)


@PINNED
class ProjectionPortTest(stand.ProjectsStand):
    start_gateway = wire.FourProjectsEndToEnd.start_gateway
    stop_gateway = wire.FourProjectsEndToEnd.stop_gateway
    http = wire.FourProjectsEndToEnd.http
    guest = wire.FourProjectsEndToEnd.guest
    call = snapshot.TransferTest.call

    def setUp(self):
        super().setUp()
        self.gateway = None
        self.addCleanup(self.stop_gateway)
        self.settings('add', request={'alias': 'p1', 'repository': 'owner/alpha', 'projectionGate': True,
                                      'baseBranch': 'main'}, token=stand.GITHUB_TOKEN)
        self.catalog = ProjectCatalog(self.state)
        self.store = self.catalog.store_of('p1')
        self.folder = self.catalog.store_public(self.store)
        self.hidden = self.catalog.store_private(self.store)
        self.index = self.public / 'projects.json'
        self.sync()

    def view(self):
        return self.folder / (self.folder / 'current').read_text().strip() / 'clean.git'

    def test_require_verified_writer_and_policy_on_every_request(self):
        address = self.start_gateway()
        url = address + '/p1.git/info/refs?service=git-upload-pack'
        capabilities = address + '/atrice/capabilities'
        self.assertEqual(self.http(url)[0], 503)
        self.assertEqual(json.loads(self.http(capabilities)[1])['projects'], [])
        self.start_writer()
        self.assertEqual(self.http(url)[0], 200)
        self.assertEqual(json.loads(self.http(capabilities)[1])['projects'][0]['alias'], 'p1')
        manifest = self.index.read_text()
        altered = json.loads(manifest)
        altered['projects']['p1']['access']['workspace'] = MARKER
        self.index.write_text(json.dumps(altered))
        self.assertEqual(self.http(url)[0], 503)
        self.assertEqual(json.loads(self.http(capabilities)[1])['projects'], [])
        self.index.write_text(manifest)
        # Подмена бинарника и смена политики без переиздания манифеста.
        replacement = self.bin / 'gitleaks'
        replacement.write_text('#!/bin/sh\nexit 0\n')
        replacement.chmod(0o700)
        self.assertEqual(self.http(url)[0], 503)
        replacement.unlink()
        self.assertEqual(self.http(url)[0], 200)
        (self.hidden / 'audit-rules.json').write_text('{}')
        self.assertEqual(self.http(url)[0], 503)
        self.assertFalse(self.listing()['p1']['served'])

    def test_http_ref_pointer_and_manifest_swaps_cannot_fallback(self):
        self.start_writer()
        url = self.start_gateway() + '/p1.git/info/refs?service=git-upload-pack'
        self.assertEqual(self.http(url)[0], 200)
        view = self.view()
        text = self.index.read_text()
        manifest = json.loads(text)
        entry = manifest['projects']['p1']
        del entry['projection']
        self.index.write_text(json.dumps(manifest))
        self.assertEqual(self.http(url)[0], 503)
        entry['store'] = self.store
        self.index.write_text(json.dumps(manifest))
        self.assertEqual(self.http(url)[0], 409)
        self.index.write_text(text)
        (self.folder / 'current').write_text('view-0123456789\n')
        self.assertEqual(self.http(url)[0], 409)
        (self.folder / 'current').write_text(view.parent.name + '\n')
        branch = 'leaked-' + MARKER
        self.git('-C', str(view), 'branch', branch, 'HEAD')
        status, response = self.http(url)
        self.assertEqual(status, 503)
        self.assertFalse(response)
        self.assertFalse(self.listing()['p1']['served'])
        audit = self.manage('vm-git-audit', extra={'ALIAS': 'p1'})
        self.assertNotIn(MARKER, audit.stdout + audit.stderr)
        self.assertNotIn(MARKER, (self.hidden / 'audit-report.json').read_text())

    def test_returning_old_manifest_and_pointer_after_opt_in_is_denied(self):
        self.settings('update', 'p1', request={'projectionGate': False})
        self.sync()
        legacy = self.index.read_bytes()
        before = (self.folder / 'current').read_bytes()
        url = self.start_gateway() + '/p1.git/info/refs?service=git-upload-pack'
        self.assertEqual(self.http(url)[0], 200)
        self.settings('update', 'p1', request={'projectionGate': True})
        self.index.write_bytes(legacy)
        self.assertEqual(self.http(url)[0], 409)
        self.sync()
        self.index.write_bytes(legacy)
        (self.folder / 'current').write_bytes(before)
        self.assertEqual(self.http(url)[0], 409)

    def test_direct_and_rebuild_rollback_not_available_for_mandated_profile(self):
        self.settings('update', 'p1', request={'alias': 'project'})
        self.sync()
        denied = self.settings('rollback', check=False)
        self.assertNotEqual(denied.returncode, 0)
        self.assertFalse(self.catalog.legacy_config.exists())
        previous = self.view()
        result = self.manage('vm-git-host-rebuild', extra={'ALIAS': 'project'})
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertTrue(self.listing()['project']['served'])
        current = self.view()
        self.assertNotEqual(previous, current)
        result = self.manage('vm-git-host-rebuild-rollback', extra={'ALIAS': 'project'})
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(self.view(), current)
        self.assertTrue(self.listing()['project']['served'])

    def test_failed_rescan_closes_last_generation_and_no_skip_for_filter(self):
        self.start_writer()
        url = self.start_gateway() + '/p1.git/info/refs?service=git-upload-pack'
        self.assertEqual(self.http(url)[0], 200)
        self.settings('rules', 'p1', 'filter', request={'replace': [{'from': MARKER, 'to': 'safe'}]})
        for size in (0, gate.LIMIT + 1):
            with self.subTest(size=size):
                seed = self.work / 'seed-alpha'
                body = b'\0' + MARKER.encode() if not size else b'z' * (size - len(MARKER)) + MARKER.encode()
                (seed / 'sample.txt').write_bytes(body)
                self.git('-C', str(seed), 'add', '-A')
                self.git('-C', str(seed), 'commit', '-qm', 'non-text', env=stand.OWNER)
                self.git('-C', str(seed), 'push', '-q', 'origin', 'main')
                result = self.sync(check=False)
                self.assertNotEqual(result.returncode, 0)
                self.assertNotIn(MARKER, result.stderr + result.stdout)
                self.assertIn('(too-large)' if size else '(nul)', result.stderr)
                self.assertEqual(json.loads(self.index.read_bytes())['projects'], {})
                self.assertEqual(self.http(url)[0], 404)
                self.assertFalse(self.listing()['p1']['served'])
                for path in (self.hidden / 'audit-candidate.json', self.hidden / 'status.json'):
                    self.assertNotIn(MARKER, path.read_text())

    def test_revision_changed_after_audit_is_never_published(self):
        allowed = self.view()
        code = self.project / 'v2/host/git_audit.py'
        with code.open('a') as file:
            file.write("\nif __name__ == '__main__' and arguments.candidate:\n"
                       "    subprocess.run(['git', '-C', str(arguments.candidate), 'branch', "
                       "'other', 'HEAD'], check=True)\n")
        response = self.sync(check=False)
        self.assertNotEqual(response.returncode, 0)
        self.assertIn('(revision)', response.stderr)
        self.assertEqual(allowed, self.view())
        self.assertFalse(self.listing()['p1']['served'])
        self.assertEqual(json.loads(self.index.read_bytes())['projects'], {})

    def test_scanner_timeout_closes_previously_served_route(self):
        self.start_writer()
        address = self.start_gateway()
        url = address + '/p1.git/info/refs?service=git-upload-pack'
        self.assertEqual(self.http(url)[0], 200)
        code = self.project / 'v2/host/projection_scanner.py'
        code.write_text(code.read_text().replace('SCAN_TIMEOUT = 30', 'SCAN_TIMEOUT = 0.000001'))
        response = self.sync(check=False)
        self.assertNotEqual(response.returncode, 0)
        self.assertIn('(scanner-timeout)', response.stderr)
        self.assertFalse(self.listing()['p1']['served'])
        self.assertEqual(self.http(url), (404, b''))

    def test_transfer_handoff_and_revocation_recheck_same_policy(self):
        self.env['ATRICE_HANDOFF_ONLY'] = '1'
        request = {'project': 'p1', 'source': self.VM, 'branches': []}
        preview = self.call('preview', **request)
        share = self.call('share', **request, revision=preview['revision'])
        alias = share['alias']
        self.start_writer()
        address = self.start_gateway()
        url = address + '/' + alias + '.git'
        clone = self.work / 'copy'
        self.guest('clone', '-q', url, str(clone))
        self.commit(clone, 'work.txt', 'published\n')
        self.guest('push', '-q', 'origin', 'HEAD:handoff/main', cwd=clone)
        refs = self.guest('ls-remote', url)
        self.assertIn('refs/heads/handoff/main', refs.stdout)
        self.settings('rules', 'p1', 'audit', request={'markers': [MARKER]})
        self.assertNotEqual(self.guest('ls-remote', url, check=False).returncode, 0)
        self.assertNotIn(alias, json.loads(self.index.read_bytes())['projects'])

    def test_push_rescanned_before_upstream_and_before_republication(self):
        self.settings('update', 'p1', request={'write': True, 'writeBranch': 'agent/task'})
        self.sync()
        self.start_writer()
        address = self.start_gateway()
        url = address + '/p1.git'
        clone = self.work / 'guest'
        self.guest('clone', '-qb', 'work', url, str(clone))
        self.commit(clone, 'work.txt', 'reviewed\n')
        result = self.guest('push', '-q', 'origin', 'work', cwd=clone, check=False)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertTrue(self.listing()['p1']['served'])
        expected = self.guest('rev-parse', 'HEAD', cwd=clone).stdout.strip()
        self.assertIn(expected, self.guest('ls-remote', url, 'work').stdout)
        heads = self.heads(self.alpha)
        from projection_corpus import Case
        value = Case(9, True).marker
        self.commit(clone, 'secret.txt', 'api_key = "' + value + '"\n')
        result = self.guest('push', 'origin', 'work', cwd=clone, check=False)
        self.assertNotEqual(result.returncode, 0)
        self.assertFalse(value in result.stdout + result.stderr)
        self.assertEqual(heads, self.heads(self.alpha))
