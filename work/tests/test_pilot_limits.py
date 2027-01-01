"""Отрицательные пробы только на созданных здесь данных и дочерних процессах."""

import subprocess
import sys

from pilot_helpers import PILOT, PilotTest


class LocalLimitsTest(PilotTest):
    def child(self, body, **kwargs):
        # Тело задаётся константой теста. Публичный CLI его не принимает.
        bootstrap = 'import os, sys\nsys.path.insert(0, sys.argv[1])\n'
        return subprocess.run([sys.executable, '-I', '-B', '-S', '-c', bootstrap + body,
                               str(PILOT), str(self.run_dir)], env={}, cwd=self.base,
                              timeout=12, stderr=subprocess.PIPE, **kwargs)

    def test_kernel_limits_file_size_and_denies_reading_neighbor(self):
        marker = self.base / 'neighbor'
        marker.write_bytes(b'fixture-only')
        path = self.base / 'out'
        with path.open('xb') as dest:
            proc = self.child("""
import errno
from sealed_fixture import seal
seal()
try:
    os.open('neighbor', os.O_RDONLY)
except OSError as error:
    if error.errno != errno.EPERM:
        os._exit(2)
else:
    os._exit(3)
size = os.write(1, b'a' * 300)
os._exit(0 if size == 256 else 4)
""", stdout=dest, stdin=subprocess.DEVNULL)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(path.read_bytes(), b'a' * 256)
        self.assertEqual(marker.read_bytes(), b'fixture-only')

    def test_crash_after_intent_keeps_the_same_unknown_trial(self):
        proc = self.child("""
import pilot_lab as lab
os.umask(0o077)
lab.terminal = lambda: None
lab.decide = lambda *args, **kwargs: True
def interrupted(fd, budget):
    os.mkdir('residue', mode=0o700, dir_fd=fd)
    os._exit(91)
lab.run_once = interrupted
lab.rehearse(sys.argv[2])
""", stdout=subprocess.PIPE, stdin=subprocess.DEVNULL)
        self.assertEqual(proc.returncode, 91, proc.stderr)
        self.assertFalse(proc.stdout)
        first = self.call('recover', self.run_dir, rc=3)
        self.assertEqual(first['state'], 'unknown')
        self.assertEqual(first['effect'], 'unknown')
        self.assertTrue(first['residue'])
        self.assertFalse(first['retry'])
        self.assertNotIn('report', first)
        self.assertEqual(self.call('recover', self.run_dir, rc=3), first)

    def test_absolute_timeout_kills_and_reaps_local_child(self):
        # Блокируем чтение на пустом канале. Процесс не выполняет вычислений и не открывает сеть.
        proc = self.child("""
import subprocess
import pilot_lab as lab
os.umask(0o077)
lab.terminal = lambda: None
lab.decide = lambda *args, **kwargs: True
initial = subprocess.run
read, write = os.pipe()
def slow(command, **kwargs):
    kwargs.update(stdin=read, timeout=0.2)
    return initial([sys.executable, '-I', '-S', '-B', '-c', 'import os; os.read(0, 1)'], **kwargs)
lab.subprocess.run = slow
try:
    lab.rehearse(sys.argv[2])
except subprocess.TimeoutExpired:
    try:
        os.waitpid(-1, os.WNOHANG)
    except ChildProcessError:
        os._exit(92)
finally:
    os.close(read)
    os.close(write)
""", stdout=subprocess.PIPE, stdin=subprocess.DEVNULL)
        self.assertEqual(proc.returncode, 92, proc.stderr)
        result = self.call('recover', self.run_dir, rc=3)
        self.assertEqual(result['state'], 'unknown')
        self.assertFalse(result['residue'])
        self.assertNotIn('report', result)
