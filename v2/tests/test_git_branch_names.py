"""Имена веток upstream с точкой: release/1.0, hotfix/2.3.1.

Воспроизведение блокера 0.1.2: релизные ветки с версией в имени нельзя
выбрать ни веткой чтения, ни веткой записи, потому что шаблон имени ветки
не допускает точку. Небезопасные имена должны по-прежнему отклоняться.
"""

import importlib.util
import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / 'v2/host'))
import git_projects  # noqa: E402

spec = importlib.util.spec_from_file_location('git_mirror', ROOT / 'v2/git-mirror.py')
assert spec and spec.loader
git_mirror = importlib.util.module_from_spec(spec)
spec.loader.exec_module(git_mirror)

DOTTED = ('release/1.0', 'hotfix/2.3.1', 'release-2024.12', 'v1.x', 'agent/fix-1.2')
UNSAFE = ('release/../main', 'release..1', '.hidden', 'release/.1', 'release/1.', 'x.lock', 'x.lock/y',
          'release/', '/release', 'a//b', '-x', 'x y', 'x:y', 'x~1', 'x^1', 'x?', 'x*', 'x[1]', 'x\\y',
          '@{1}', 'x@{1}', 'x"y', "x'y", '', 'a' * 121)
TOKEN = 'fixture_branch_token_0701'


def request(**fields: object) -> dict[str, object]:
    return {'provider': 'github', 'repository': 'synth-org/orders', **fields}


class BranchNamesTest(unittest.TestCase):
    def accepted(self, **fields: object) -> bool:
        try:
            git_projects.Project.settings_from_request(request(**fields), TOKEN)
            return True
        except git_projects.SettingsRefused:
            return False

    def test_dotted_release_branch_can_be_read(self) -> None:
        for branch in DOTTED:
            with self.subTest(branch=branch):
                self.assertTrue(self.accepted(readBranches={'base': branch}))

    def test_dotted_branch_can_be_written(self) -> None:
        for branch in DOTTED:
            with self.subTest(branch=branch):
                self.assertTrue(self.accepted(write=True, writeBranch=branch))

    def test_unsafe_names_are_refused_everywhere(self) -> None:
        for branch in UNSAFE:
            with self.subTest(branch=branch):
                self.assertFalse(self.accepted(readBranches={'base': branch}))
                self.assertFalse(self.accepted(write=True, writeBranch=branch))
                if len(branch) <= 120:  # длину проверяет отдельное условие
                    self.assertIsNone(git_mirror.UPSTREAM_BRANCH.fullmatch(branch))
        for branch in ('main', 'master'):
            self.assertFalse(self.accepted(write=True, writeBranch=branch))

    def test_engine_and_git_agree(self) -> None:
        """Каждое принятое имя git тоже считает корректным именем ветки."""
        for branch in DOTTED + UNSAFE:
            with self.subTest(branch=branch):
                ours = git_mirror.UPSTREAM_BRANCH.fullmatch(branch) is not None and len(branch) <= 120
                theirs = subprocess.run(['git', 'check-ref-format', '--branch', branch],
                                        capture_output=True).returncode == 0
                if ours:
                    self.assertTrue(theirs)

    @unittest.skipUnless(subprocess.run(['sh', '-c', 'command -v node'], capture_output=True).returncode == 0,
                         'нужен node')
    def test_gateway_accepts_dotted_branches(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            config = Path(temporary) / 'repository.json'
            config.write_text(json.dumps({'repository': 'synth-org/orders', 'token': TOKEN, 'write': True,
                                          'writeBranch': 'agent/fix-1.2', 'readBranches': {'base': 'release/1.0'}}))
            result = subprocess.run(['node', str(ROOT / 'v2/git-gateway.cjs'), '--read-branches', str(config)],
                                    capture_output=True, text=True, timeout=120)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertIn('release/1.0', result.stdout)


if __name__ == '__main__':
    unittest.main()
