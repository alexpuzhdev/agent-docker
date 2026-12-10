"""Обратная публикация из очищенного зеркала в upstream GitLab (синтетика).

Гость меняет обычные файлы. Результирующая ветка записи должна:
- сохранять байт-в-байт всё, чего гость не видит или не может менять: CI
  (.gitlab-ci.yml с include), служебные файлы провайдера, исключённые
  фильтром файлы, исходные строки фильтрованных файлов;
- в диффе относительно основы (как MR) содержать только изменения агента.

Изменение фильтрованного файла, создание или изменение исключённого пути и
служебных файлов отклоняются целиком, без записи в upstream. Секреты в
гостевую копию не попадают. Оба режима истории: снимки и проекция веток.
"""

import json
import subprocess
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from test_git_projects import GITLAB_ORIGIN, GITLAB_TOKEN, GUEST, OWNER, ProjectsStand  # noqa: E402

INTERNAL = 'git.corp-synth.test'
CI = (b'include:\r\n  - project: group/ci-templates\r\n    file: /templates/build.yml\r\n'
      b'  - local: ci/build.yml\r\nvariables:\r\n  INTERNAL_URL: "https://' + INTERNAL.encode() + b'/api"  \r\n')
UPSTREAM = {
    '.gitlab-ci.yml': CI,
    '.gitlab/merge_request_templates/default.md': b'## MR\n',
    'CODEOWNERS': b'* @owner-synth\n',
    'ci/build.yml': b'build:\n  script: make\n',
    'tools/tool.bin': bytes(range(256)) * 64,
    'vendor/sdk.deb': b'!<arch>\n' + b'\0' * 4096,
    'config/app.conf': (f'name = app\nendpoint = https://{INTERNAL}/v1\nretries = 3\n\n\n\n\n\n'
                        'timeout = 30\nlog = info\n').encode(),
    'src/main.py': b'def main():\n    return 1\n',
    'src/rename_me.py': b'VALUE = 42\n',
    'docs/old.md': b'# Old\n',
    'README.md': b'# App\n',
    'src/win.txt': b'first line\r\nsecond line  \r\nthird\r\n',
    'scripts/run.sh': b'#!/bin/sh\necho run\n',
}
FILTER = {'exclude': ['tools/tool.bin', 'vendor/*.deb'],
          'replace': [{'from': INTERNAL, 'to': 'git.example.invalid'}]}
# Режим: (ветки чтения, ветка записи). У каждого проекта своя ветка записи.
MODES = {'снимки': ({}, 'agent/task'), 'история': ({'base': 'main'}, 'agent/task-hist')}


class PushBackTest(ProjectsStand):
    def setUp(self) -> None:
        super().setUp()
        self.app = self.gitlab / 'group/app.git'
        self.git('init', '-q', '--bare', '--initial-branch=main', str(self.app))
        seed = self.work / 'app-seed'
        self.git('init', '-q', '--initial-branch=main', str(seed))
        for name, content in UPSTREAM.items():
            (seed / name).parent.mkdir(parents=True, exist_ok=True)
            (seed / name).write_bytes(content)
        (seed / 'scripts/run.sh').chmod(0o755)
        self.git('-C', str(seed), 'add', '-A')
        self.git('-C', str(seed), 'commit', '-qm', 'Исходное состояние', env=OWNER)
        self.git('-C', str(seed), 'push', '-q', str(self.app), 'main', 'main:agent/task', 'main:agent/task-hist')
        self.socket_path: Path | None = None
        self.branch = 'agent/task'

    def add_app(self, alias: str, reads: dict[str, str], branch: str) -> None:
        self.branch = branch
        self.settings('add', request={'alias': alias, 'provider': 'gitlab', 'origin': GITLAB_ORIGIN,
                                      'repository': 'group/app', 'write': True, 'writeBranch': branch,
                                      'readBranches': reads}, token=GITLAB_TOKEN)
        result = self.manage('vm-git-projects', 'rules', alias, 'filter', stdin=json.dumps(FILTER))
        self.assertEqual(result.returncode, 0, result.stderr)
        result = self.manage('vm-git-projects', 'rules', alias, 'audit', stdin=json.dumps({'domains': ['corp-synth.test']}))
        self.assertEqual(result.returncode, 0, result.stderr)
        self.sync(alias)
        self.socket_path = self.socket_path or self.start_writer()

    def upstream_tree(self, revision: str) -> dict[str, str]:
        listing = self.git('-C', str(self.app), 'ls-tree', '-r', '-z', revision)
        return {line.split('\t', 1)[1]: line.split()[2] for line in listing.split('\0') if line}

    def mr_diff(self) -> list[str]:
        return self.git('-C', str(self.app), 'diff', '--name-status', '-M', f'main...{self.branch}').split('\n')[:-1]

    def guest_commit(self, guest: Path, change: callable, message: str = 'Правка агента') -> None:  # type: ignore[valid-type]
        change(guest)
        self.git('-C', str(guest), 'add', '-A')
        self.git('-C', str(guest), 'commit', '-qm', message, env=GUEST)

    def push(self, alias: str, guest: Path) -> subprocess.CompletedProcess[str]:
        assert self.socket_path is not None
        return self.guest_push(alias, guest, self.socket_path)

    def assert_guest_clean(self, alias: str) -> None:
        dump = subprocess.run(['git', '-C', str(self.served(alias)), 'cat-file', '--batch-all-objects', '--batch'],
                              env=self.env, capture_output=True).stdout
        self.assertNotIn(INTERNAL.encode(), dump, 'секрет не попал в гостевую копию')
        self.assertNotIn(UPSTREAM['tools/tool.bin'][:512], dump)
        self.assertNotIn(b'ci-templates', dump, 'CI не выдаётся гостю')

    # Проверки.

    def test_agent_changes_only_and_hidden_files_byte_for_byte(self) -> None:
        for mode, (reads, branch) in MODES.items():
            with self.subTest(mode=mode):
                alias = 'snap' if not reads else 'hist'
                self.add_app(alias, reads, branch)
                guest = self.guest_clone(alias)
                self.assertFalse((guest / '.gitlab-ci.yml').exists())
                self.assertFalse((guest / 'tools/tool.bin').exists())
                self.assertIn(b'git.example.invalid', (guest / 'config/app.conf').read_bytes())
                self.assert_guest_clean(alias)
                base = self.upstream_tree('main')

                # Несколько коммитов: изменение, новый файл, удаление, переименование.
                self.guest_commit(guest, lambda g: ((g / 'src/main.py').write_bytes(b'def main():\n    return 2\n'),
                                                    (g / 'src/win.txt').write_bytes(b'first line\r\nsecond line  \r\n'
                                                                                    b'third, agent\r\n'),
                                                    (g / 'scripts/run.sh').write_bytes(b'#!/bin/sh\necho agent\n')))
                self.guest_commit(guest, lambda g: (g / 'src/extra.py').write_bytes(b'EXTRA = True\n'), 'Новый файл')
                self.guest_commit(guest, lambda g: (self.git('-C', str(g), 'rm', '-q', 'docs/old.md'),
                                                    self.git('-C', str(g), 'mv', 'src/rename_me.py', 'src/renamed.py')),
                                  'Удаление и переименование')
                pushed = self.push(alias, guest)
                self.assertEqual(pushed.returncode, 0, pushed.stderr)
                result = self.upstream_tree(self.branch)
                changed = {path for path in set(base) | set(result) if base.get(path) != result.get(path)}
                self.assertEqual(changed, {'src/main.py', 'src/extra.py', 'docs/old.md', 'src/rename_me.py',
                                           'src/renamed.py', 'src/win.txt', 'scripts/run.sh'},
                                 'в ветке только изменения агента')
                self.assertEqual(sorted(self.mr_diff()), sorted([
                    'A\tsrc/extra.py', 'D\tdocs/old.md', 'M\tsrc/main.py', 'R100\tsrc/rename_me.py\tsrc/renamed.py',
                    'M\tsrc/win.txt', 'M\tscripts/run.sh']), 'MR-дифф относительно основы')
                for path in ('src/main.py', 'src/extra.py', 'src/renamed.py', 'src/win.txt', 'scripts/run.sh'):
                    self.assertEqual(self.upstream_file_bytes(self.branch, path), (guest / path).read_bytes(),
                                     f'{path}: байты агента без нормализации')
                mode = self.git('-C', str(self.app), 'ls-tree', self.branch, 'scripts/run.sh').split()[0]
                self.assertEqual(mode, '100755', 'исполняемый бит сохранён')
                for path in ('.gitlab-ci.yml', '.gitlab/merge_request_templates/default.md', 'CODEOWNERS',
                             'ci/build.yml', 'tools/tool.bin', 'vendor/sdk.deb', 'config/app.conf'):
                    self.assertEqual(self.upstream_file_bytes(self.branch, path), UPSTREAM[path], path)
                log = self.git('-C', str(self.app), 'log', '--format=%s', f'main..{self.branch}').split('\n')[:-1]
                self.assertEqual(log, ['Удаление и переименование', 'Новый файл', 'Правка агента'])
                self.sync(alias)
                self.assert_guest_clean(alias)

                # Повтор: тот же push ничего не пишет повторно, следующий продолжает ветку.
                before = self.git('-C', str(self.app), 'rev-parse', self.branch)
                again = self.push(alias, guest)
                self.assertEqual(self.git('-C', str(self.app), 'rev-parse', self.branch), before)
                self.assertNotIn('rejected', again.stderr)
                self.guest_commit(guest, lambda g: (g / 'README.md').write_bytes(b'# App\n\nAgent note\n'), 'Ещё правка')
                self.assertEqual(self.push(alias, guest).returncode, 0)
                self.assertEqual(self.upstream_file_bytes(self.branch, '.gitlab-ci.yml'), CI)
                self.assertEqual(self.git('-C', str(self.app), 'rev-parse', f'{self.branch}^'), before)

    def upstream_file_bytes(self, revision: str, path: str) -> bytes:
        return subprocess.run(['git', '-C', str(self.app), 'show', f'{revision}:{path}'], env=self.env,
                              capture_output=True, check=True).stdout

    def test_protected_paths_are_refused_without_upstream_write(self) -> None:
        for mode, (reads, branch) in MODES.items():
            alias = 'snap' if not reads else 'hist'
            self.add_app(alias, reads, branch)
            cases = {
                'независимая строка фильтрованного файла': lambda g: (g / 'config/app.conf').write_bytes(
                    (g / 'config/app.conf').read_bytes().replace(b'log = info', b'log = debug')),
                'строка с заменой (конфликт)': lambda g: (g / 'config/app.conf').write_bytes(
                    (g / 'config/app.conf').read_bytes().replace(b'git.example.invalid', b'example.org')),
                'исключённый путь': lambda g: ((g / 'tools').mkdir(exist_ok=True),
                                               (g / 'tools/tool.bin').write_bytes(b'agent')),
                'исключённый шаблон': lambda g: ((g / 'vendor').mkdir(exist_ok=True),
                                                 (g / 'vendor/new.deb').write_bytes(b'agent')),
                'CI': lambda g: (g / '.gitlab-ci.yml').write_bytes(b'stages: [x]\n'),
                'служебный каталог .gitlab': lambda g: ((g / '.gitlab').mkdir(exist_ok=True),
                                                        (g / '.gitlab/x.md').write_bytes(b'x\n')),
                'CODEOWNERS': lambda g: (g / 'CODEOWNERS').write_bytes(b'* @agent\n'),
            }
            for name, change in cases.items():
                with self.subTest(mode=mode, case=name):
                    guest = self.guest_clone(alias)
                    before = self.git('-C', str(self.app), 'rev-parse', self.branch)
                    self.guest_commit(guest, change)
                    refused = self.push(alias, guest)
                    self.assertNotEqual(refused.returncode, 0)
                    self.assertIn('agent-docker:', refused.stderr)
                    self.assertEqual(self.git('-C', str(self.app), 'rev-parse', self.branch), before,
                                     'upstream не изменён')
                    self.assertNotIn(INTERNAL, refused.stderr)
            self.assert_guest_clean(alias)


if __name__ == '__main__':
    import unittest
    unittest.main()
