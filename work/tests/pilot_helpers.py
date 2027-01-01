"""Клиент внешнего CLI и отдельный терминал для тестовой роли оператора."""

import json
from functools import lru_cache
import os
from pathlib import Path
import pty
import re
import select
import subprocess
import sys
import tempfile
import time
import unittest

from fixture import STAND, WORK

PILOT = WORK / 'kvm_pilot'
CLI = [*STAND[:3], '-S', PILOT]
sys.path.insert(0, str(PILOT))
sys.path.insert(0, str(WORK))
from kvm_pilot import __main__ as entry


@lru_cache(maxsize=1)
def build_image():
    """Сборка обычным binutils в пустом каталоге. Образ нигде не исполняется."""
    with tempfile.TemporaryDirectory() as tmp:
        for command in (['/usr/bin/as', '--32', '-o', 'boot.o', PILOT / 'boot.s'],
                        ['/usr/bin/ld', '-m', 'elf_i386', '--oformat', 'binary', '-Ttext', '0x7c00',
                         '-e', '_start', '-o', 'base.raw', 'boot.o']):
            subprocess.run(command, env={}, cwd=tmp, check=True, capture_output=True, timeout=10)
        return (Path(tmp) / 'base.raw').read_bytes()


class PilotTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.base = Path(temp.name)
        self.run_dir = self.base / 'run'

    def reply(self, output):
        self.assertNotIn(str(self.base).encode(), output)
        self.assertNotIn(b'never-reveal', output)
        result = json.loads(output)
        self.assertIs(result['pilot_ready'], False)
        self.assertIs(result['synthetic'], True)
        self.assertEqual(result['gate'], 'closed')
        return result

    def call(self, *args, data=b'', rc=0):
        proc = subprocess.run([*CLI, *args], input=data, capture_output=True, timeout=12,
                              env={'PILOT_APPROVED': 'true', 'GIT_TOKEN': 'never-reveal'}, cwd=self.base)
        self.assertEqual(proc.returncode, rc, proc.stdout)
        self.assertEqual(proc.stderr, b'')
        return self.reply(proc.stdout)

    def terminal(self, verb='REHEARSE', rc=0, during=None, *, loader=False):
        master, slave = pty.openpty()
        action = 'loader-test' if loader else 'rehearse'
        try:
            with subprocess.Popen([*CLI, action, self.run_dir], stdin=slave, stderr=slave,
                                  stdout=subprocess.PIPE, cwd=self.base,
                                  env={'SSH_AUTH_SOCK': 'never-reveal'}) as proc:
                try:
                    prompt = b''
                    deadline = time.monotonic() + 10
                    while True:
                        self.assertTrue(select.select([master], [], [], max(0, deadline - time.monotonic()))[0])
                        prompt += os.read(master, 4096)
                        prefix = b'SIMULATE' if loader else b'REHEARSE'
                        match = re.search(prefix + rb' ([0-9a-f]{8}).*REJECT \1\.', prompt)
                        if match:
                            break
                    self.assertNotIn(b'never-reveal', prompt)
                    self.assertNotIn(str(self.base).encode(), prompt)
                    self.assertIn(b'retry.json', prompt)
                    self.assertIn(b'loader_sha256' if loader else b'seccomp', prompt)
                    if during:
                        during()
                    os.write(master, verb.encode('ascii') + b' ' + match[1] + b'\n')
                    output, _ = proc.communicate(timeout=12)
                    self.assertEqual(proc.returncode, rc, output)
                    return self.reply(output)
                finally:
                    if proc.poll() is None:
                        proc.kill()
        finally:
            os.close(master)
            os.close(slave)
