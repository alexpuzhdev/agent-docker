"""Подтверждение версии картинки после визуальной проверки (синтетика).

Подтверждение привязано к проекту (хранилищу), точному пути, SHA-256 файла,
части и SHA-256 картинки, причине visual-review. Действует только после
чистой машинной проверки версии. Другая версия, путь, проект или вложение
снова блокируют; находки, ключи, неподдерживаемые, повреждённые и
зашифрованные файлы и лимиты подтверждением не снимаются.
"""

import hashlib
import json
import shutil
import subprocess
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import synthetic_binaries as synth  # noqa: E402
from test_git_projects import GITHUB_TOKEN, GUEST, OWNER, ProjectsStand  # noqa: E402

MARKER = 'Ivan Synth'
RULES = {'domains': ['corp-synth.test'], 'markers': [MARKER]}


class VisualApprovalTest(ProjectsStand):
    def setUp(self) -> None:
        super().setUp()
        self.env['ATRICE_OPERATOR'] = 'operator-synth'
        self.images = {'image1.png': synth.png(16, 16), 'image2.png': synth.png(32, 32)}

    # Стенд.

    def owner_commit(self, files: dict[str, bytes | None], branches: tuple[str, ...] = ('main', 'agent/task'),
                     source: str = 'main') -> None:
        seed = self.work / f'owner-{time.monotonic_ns()}'
        self.git('clone', '-q', '--branch', source, str(self.alpha), str(seed))
        for name, content in files.items():
            path = seed / name
            if content is None:
                path.unlink()
                continue
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(content)
        self.git('-C', str(seed), 'add', '-A')
        self.git('-C', str(seed), 'commit', '-qm', 'Ресурсы владельца', env=OWNER)
        self.git('-C', str(seed), 'push', '-q', 'origin', *[f'HEAD:{branch}' for branch in branches])

    def add_site(self, alias: str = 'site', write: bool = True) -> None:
        request = {'alias': alias, 'provider': 'github', 'repository': 'owner/alpha', 'write': write,
                   'readBranches': {'base': 'main'}}
        if write:
            request['writeBranch'] = 'agent/task'
        self.settings('add', request=request, token=GITHUB_TOKEN)
        result = self.manage('vm-git-projects', 'rules', alias, 'audit', stdin=json.dumps(RULES))
        self.assertEqual(result.returncode, 0, result.stderr)

    def standard_history(self) -> None:
        """Ресурсы приложения и исторический скриншот, удалённый позже."""
        self.owner_commit({'assets/logo.png': synth.png(64, 64), 'assets/app.ico': synth.ico([synth.png(16, 16),
                                                                                              synth.bmp_dib()]),
                           'docs/guide.docx': synth.docx([['Руководство']], media=self.images),
                           'shots/old.png': synth.png(1280, 800)})
        self.owner_commit({'shots/old.png': None})

    def visual(self, alias: str, action: str, request: dict[str, object] | None = None,
               check: bool = True) -> subprocess.CompletedProcess[str]:
        result = self.manage('vm-git-projects', 'visual', alias, action,
                             stdin=json.dumps(request) if request is not None else '')
        if check:
            self.assertEqual(result.returncode, 0, result.stderr)
        return result

    def pending(self, alias: str = 'site') -> dict[tuple[str, str], dict[str, object]]:
        listing = json.loads(self.visual(alias, 'list').stdout)
        return {(item['path'], item['part']): item for item in listing['pending']}

    def approve(self, item: dict[str, object], alias: str = 'site', check: bool = True,
                note: str = 'просмотрено: внутренних данных нет') -> subprocess.CompletedProcess[str]:
        request = {key: item[key] for key in ('path', 'sha256', 'part', 'partSha256')}
        return self.visual(alias, 'approve', {**request, 'note': note}, check=check)

    def store_id(self, alias: str = 'site') -> str:
        """Идентификатор хранилища из приватного каталога: неопубликованного
        проекта нет в публичном манифесте."""
        catalog = json.loads((self.private / 'projects.json').read_text())
        return next(str(item['store']) for item in catalog['projects'] if item['alias'] == alias)

    def store_private(self, alias: str = 'site') -> Path:
        return self.private / 'projects' / self.store_id(alias)

    def report(self, alias: str = 'site') -> dict[str, object]:
        return json.loads((self.store_private(alias) / 'audit-candidate.json').read_text())

    # Проверки.

    def test_review_cycle_png_ico_docx_and_history(self) -> None:
        self.standard_history()
        self.add_site()
        self.assertNotEqual(self.sync('site', check=False).returncode, 0)
        listing = self.visual('site', 'list')
        self.assertNotIn('PNG', listing.stdout.replace('png', ''), 'список без содержимого картинок')
        pending = self.pending()
        self.assertEqual(set(pending), {
            ('assets/logo.png', 'pixels'), ('assets/app.ico', 'pixels'), ('assets/app.ico', 'image0/pixels'),
            ('docs/guide.docx', 'word/media/image1.png/pixels'), ('docs/guide.docx', 'word/media/image2.png/pixels'),
            ('shots/old.png', 'pixels')})
        for item in pending.values():
            self.assertTrue(item['approvable'])
            self.assertRegex(str(item['sha256']), r'^[0-9a-f]{64}$')
        self.assertFalse(pending[('shots/old.png', 'pixels')]['atTip'], 'историческая версия')
        # Ручной просмотр: оператор извлекает картинку на хосте и сверяет SHA-256.
        for name in ('image1.png', 'image2.png'):
            item = pending[('docs/guide.docx', f'word/media/{name}/pixels')]
            extracted = subprocess.run(
                ['bash', str(self.project / 'v2/manage.sh'), 'vm-git-projects', 'visual', 'site', 'extract'],
                input=json.dumps({key: item[key] for key in ('path', 'sha256', 'part', 'partSha256')}).encode(),
                env={**self.env, 'VM': self.VM}, capture_output=True, timeout=60)
            self.assertEqual(extracted.returncode, 0, extracted.stderr)
            self.assertEqual(extracted.stdout, self.images[name])
            self.assertEqual(hashlib.sha256(extracted.stdout).hexdigest(), item['partSha256'])
        for key, item in pending.items():
            if key not in (('docs/guide.docx', 'word/media/image2.png/pixels'), ('shots/old.png', 'pixels')):
                self.approve(item)
        self.assertNotEqual(self.sync('site', check=False).returncode, 0, 'второе вложение DOCX не подтверждено')
        self.assertEqual(set(self.pending()), {('docs/guide.docx', 'word/media/image2.png/pixels'),
                                               ('shots/old.png', 'pixels')})
        self.assertEqual(len(self.report()['approved']), 4)
        self.approve(pending[('docs/guide.docx', 'word/media/image2.png/pixels')])
        self.assertNotEqual(self.sync('site', check=False).returncode, 0, 'непроверенная историческая версия блокирует')
        self.approve(pending[('shots/old.png', 'pixels')])
        self.sync('site')
        row = self.listing()['site']
        self.assertEqual((row['state'], row['served']), ('ok', True))
        decisions = json.loads(self.visual('site', 'list').stdout)['decisions']
        self.assertEqual([(item['action'], item['operator']) for item in decisions], [('approve', 'operator-synth')] * 6)
        self.assertTrue(all(item['note'] and item['at'] for item in decisions))
        duplicate = self.approve(pending[('shots/old.png', 'pixels')], check=False)
        self.assertNotEqual(duplicate.returncode, 0)

    def approve_all(self, alias: str = 'site') -> None:
        self.sync(alias, check=False)
        for item in self.pending(alias).values():
            self.approve(item, alias)
        self.sync(alias)

    def test_other_version_path_or_attachment_blocks_again(self) -> None:
        self.standard_history()
        self.add_site()
        self.approve_all()
        cases = {
            'замена байтов': ({'assets/logo.png': synth.png(64, 64, text={'Title': 'v2'})},
                              {('assets/logo.png', 'pixels')}),
            'тот же файл по другому пути': ({'assets/copy.ico': (self.alpha_file('assets/app.ico'))},
                                            {('assets/copy.ico', 'pixels'), ('assets/copy.ico', 'image0/pixels')}),
            'одна картинка в DOCX': ({'docs/guide.docx': synth.docx([['Руководство']], media={
                **self.images, 'image2.png': synth.png(33, 32)})},
                {('docs/guide.docx', 'word/media/image1.png/pixels'), ('docs/guide.docx', 'word/media/image2.png/pixels')}),
        }
        for name, (files, expected) in cases.items():
            with self.subTest(name):
                self.owner_commit(files)
                self.assertNotEqual(self.sync('site', check=False).returncode, 0)
                self.assertEqual({key for key, item in self.pending().items()}, expected)
                for item in self.pending().values():
                    self.approve(item)
                self.sync('site')

    def alpha_file(self, path: str) -> bytes:
        return subprocess.run(['git', '-C', str(self.alpha), 'show', f'main:{path}'], env=self.env,
                              capture_output=True, check=True).stdout

    def test_revoke(self) -> None:
        self.standard_history()
        self.add_site()
        self.approve_all()
        approval = next(item for item in json.loads(self.visual('site', 'list').stdout)['approvals']
                        if item['path'] == 'assets/logo.png')
        request = {key: approval[key] for key in ('path', 'sha256', 'part', 'partSha256')}
        self.visual('site', 'revoke', {**request, 'note': 'отозвано: на логотипе внутренний адрес'})
        row = self.listing()['site']
        self.assertEqual((row['served'], row['syncRequired']), (False, True), 'отзыв действует сразу')
        self.assertNotEqual(self.sync('site', check=False).returncode, 0)
        self.assertEqual(set(self.pending()), {('assets/logo.png', 'pixels')})
        decisions = json.loads(self.visual('site', 'list').stdout)['decisions']
        self.assertEqual(decisions[-1]['action'], 'revoke')
        missing = self.visual('site', 'revoke', {**request, 'note': 'повтор'}, check=False)
        self.assertNotEqual(missing.returncode, 0)

    def test_blocking_findings_cannot_be_hidden(self) -> None:
        key_header = '-----BEGIN ' + 'PRIVATE KEY-----'
        image = {'image1.png': synth.png()}
        self.owner_commit({
            'shots/marked.png': synth.png(text={'Author': MARKER}),
            'docs/key.docx': synth.docx([[key_header]], media=image),
            'docs/macro.docx': synth.docx([['x']], media=image, extra={'word/vbaProject.bin': b'\0\1'}),
            'docs/secret.docx': synth.encrypted_flag(synth.docx([['x']], media=image)),
            'fonts/web.woff2': b'wOF2' + b'\0' * 40,
            'assets/broken.png': synth.png()[:-6],
        })
        self.add_site()
        self.assertNotEqual(self.sync('site', check=False).returncode, 0)
        pending = self.pending()
        for key in (('shots/marked.png', 'pixels'), ('docs/key.docx', 'word/media/image1.png/pixels'),
                    ('docs/macro.docx', 'word/media/image1.png/pixels')):
            with self.subTest(key=key):
                self.assertFalse(pending[key]['approvable'])
                refused = self.approve(pending[key], check=False)
                self.assertNotEqual(refused.returncode, 0)
                self.assertIn('подтверждение невозможно', refused.stderr)
        # Подложенная вручную запись тоже не снимает блокировку: аудит проверяет
        # чистоту машинной проверки сам.
        store = self.store_id()
        forged = {'version': 1, 'decisions': [], 'approvals': [
            {'store': store, 'path': item['path'], 'sha256': item['sha256'], 'part': item['part'],
             'partSha256': item['partSha256'], 'reason': 'visual-review', 'approvedAt': '2026-12-04T00:00:00Z',
             'operator': 'forged', 'note': 'подделка'} for item in pending.values()]}
        (self.store_private() / 'visual-approvals.json').write_text(json.dumps(forged))
        self.assertNotEqual(self.sync('site', check=False).returncode, 0)
        report = self.report()
        self.assertEqual(report['approved'], [])
        reasons = {(item['path'], item['reason']) for item in report['skipped']}
        for expected in (('shots/marked.png', 'visual-review'), ('docs/key.docx', 'visual-review'),
                         ('docs/secret.docx', 'encrypted'), ('fonts/web.woff2', 'binary'),
                         ('assets/broken.png', 'parse-error'), ('docs/macro.docx', 'active-content')):
            self.assertIn(expected, reasons)
        self.assertIn('private-key', {item['rule'] for item in report['findings']})
        # Подтверждать можно только visual-review: другая причина — повреждённое состояние.
        forged['approvals'][0]['reason'] = 'binary'
        (self.store_private() / 'visual-approvals.json').write_text(json.dumps(forged))
        broken = self.sync('site', check=False)
        self.assertNotEqual(broken.returncode, 0)
        self.assertIn('Подтверждения визуальной проверки повреждены', broken.stderr)

    def test_other_project_and_strict_state(self) -> None:
        self.standard_history()
        self.add_site()
        self.approve_all()
        self.add_site('copy', write=False)
        shutil.copy(self.store_private('site') / 'visual-approvals.json', self.store_private('copy') / 'visual-approvals.json')
        foreign = self.sync('copy', check=False)
        self.assertNotEqual(foreign.returncode, 0, 'подтверждения другого проекта не действуют')
        self.assertFalse(self.listing()['copy']['served'])
        (self.store_private('copy') / 'visual-approvals.json').unlink()
        self.assertNotEqual(self.sync('copy', check=False).returncode, 0, 'у копии свои подтверждения')
        self.assertEqual(len(self.pending('copy')), 6)
        (self.store_private('site') / 'visual-approvals.json').write_text('{"version": 1, "approvals": [}')
        for action, request in (('list', None), ('approve', {'path': 'x', 'sha256': 'x', 'part': 'x',
                                                              'partSha256': 'x', 'note': 'x'})):
            with self.subTest(action=action):
                refused = self.visual('site', action, request, check=False)
                self.assertNotEqual(refused.returncode, 0)
                self.assertIn('повреждён', refused.stderr)
        self.assertFalse(self.listing()['site']['served'], 'изменённый файл подтверждений снимает выдачу')
        self.assertNotEqual(self.sync('site', check=False).returncode, 0)

    def test_push_with_approved_history(self) -> None:
        self.standard_history()
        self.add_site()
        self.approve_all()
        socket_path = self.start_writer()
        guest = self.guest_clone('site')
        self.commit(guest, 'notes.txt', 'правка агента\n')
        pushed = self.guest_push('site', guest, socket_path)
        self.assertEqual(pushed.returncode, 0, pushed.stderr)
        self.assertEqual(self.upstream_file(self.alpha, 'agent/task', 'notes.txt'), 'правка агента\n')
        self.assertEqual(self.listing()['site']['state'], 'ok', 'публикация после push прошла с подтверждениями')
        before = self.git('-C', str(self.alpha), 'rev-parse', 'agent/task')
        (guest / 'screen.png').write_bytes(synth.png(48, 48))
        self.git('-C', str(guest), 'add', 'screen.png')
        self.git('-C', str(guest), 'commit', '-qm', 'Скриншот агента', env=GUEST)
        refused = self.guest_push('site', guest, socket_path)
        self.assertNotEqual(refused.returncode, 0, 'новая картинка без подтверждения не принимается')
        self.assertEqual(self.git('-C', str(self.alpha), 'rev-parse', 'agent/task'), before)


if __name__ == '__main__':
    import unittest
    unittest.main()
