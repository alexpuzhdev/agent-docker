"""Импорт хостовых модулей Git-шлюза: пакетный, модульный и запуск CLI.

Регрессия приёмки 0018: «from v2.host import git_projects» от корня
падал на импорте соседнего git_audit.
"""

import subprocess
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]


class HostImportTest(unittest.TestCase):
    def python(self, *arguments: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run([sys.executable, '-B', *arguments], cwd=ROOT, capture_output=True, text=True,
                              timeout=120)

    def test_package_import_from_root(self) -> None:
        result = self.python('-c', 'from v2.host import git_projects, git_audit, audit_inspect\n'
                                   'assert git_projects.git_audit.VisualApprovals is git_audit.VisualApprovals\n'
                                   'assert git_audit.InspectorPool.inspect_once is not None')
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_module_import_with_host_directory(self) -> None:
        result = self.python('-c', 'import sys; sys.path.insert(0, "v2/host")\n'
                                   'import git_projects, git_audit\n'
                                   'assert git_projects.git_audit is git_audit')
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_cli_entrypoints(self) -> None:
        for arguments in (('v2/host/git_projects.py', '--help'), ('v2/host/git_audit.py', '--help')):
            with self.subTest(arguments=arguments):
                result = self.python(*arguments)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertIn('usage', result.stdout)
        usage = self.python('v2/host/audit_inspect.py')
        self.assertNotEqual(usage.returncode, 0)
        self.assertIn('--serve', usage.stderr, 'точка входа разборщика сохранена')
        mirror = self.python('v2/git-mirror.py')
        self.assertIn('host-receive', mirror.stderr, 'точка входа движка сохранена')

    def test_host_locate_annotation(self) -> None:
        result = self.python('-c', 'import importlib.util, typing\n'
                                   'spec = importlib.util.spec_from_file_location("m", "v2/git-mirror.py")\n'
                                   'm = importlib.util.module_from_spec(spec); spec.loader.exec_module(m)\n'
                                   'assert typing.get_type_hints(m.HostLocate.run) == {"return": type(None)}\n'
                                   'assert m.host_locate is m.HostLocate.run')
        self.assertEqual(result.returncode, 0, result.stderr)


if __name__ == '__main__':
    unittest.main()
