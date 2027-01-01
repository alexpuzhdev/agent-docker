"""Клиент отдельного CLI и граница подставной ОС. Тесты не получают доступ к реальному KVM."""

from contextlib import contextmanager
import json
import os
import pty
import re
import select
import subprocess
import sys
from unittest.mock import patch

from pilot_helpers import CLI, PILOT, PilotTest, build_image

SERVICE = PILOT / 'service'
COMMAND = [*CLI[:-1], SERVICE]
sys.path.insert(0, str(SERVICE))
import a27_ledger as ledger
import a27_mock as mock
import a27_supervisor as supervisor

ENV = {'GIT_TOKEN': 'never-reveal', 'A27_EXECUTE': '1', 'PILOT_APPROVED': 'true',
       'SSH_AUTH_SOCK': 'never-reveal', 'PYTHONPATH': 'never-reveal', 'QEMU': '/never-reveal'}


class ServiceCase(PilotTest):
    def setUp(self):
        super().setUp()
        self.prepare(self.run_dir)

    def prepare(self, directory):
        self.run_dir = directory
        directory.mkdir(mode=0o700)
        self.image = directory / 'base.raw'
        self.image.write_bytes(build_image())
        self.image.chmod(0o400)
        self.slot = directory / ledger.SLOT

    def service(self, *args, rc=0, data=b''):
        done = subprocess.run([*COMMAND, *args], capture_output=True, env=ENV, input=data,
                              cwd=self.base, timeout=10)
        self.assertEqual(done.returncode, rc, done.stdout)
        self.assertEqual(done.stderr, b'')
        response = self.reply(done.stdout)
        self.assertEqual(response['dispatch'], 'disabled')
        return response

    def enroll(self):
        return self.service('enroll', self.run_dir)

    @contextmanager
    def operator(self, consent=True):
        mask = os.umask(0o077)
        try:
            with ledger.storage(self.run_dir) as book, patch.object(supervisor, 'terminal'), \
                    patch.object(supervisor, 'decide', return_value=consent):
                yield book
        finally:
            os.umask(mask)

    def simulate(self, host=None):
        with self.operator() as book:
            supervisor.run(book, host or mock.FixtureOS(), mock.pins())
            return supervisor.status(book, mock.pins())

    def client(self, verb=b'SERVICE-MOCK', rc=0, waiting=None):
        master, slave = pty.openpty()
        try:
            with subprocess.Popen([*COMMAND, 'simulate', self.run_dir], stdin=slave, stderr=slave,
                                  stdout=subprocess.PIPE, env=ENV, cwd=self.base) as proc:
                try:
                    text = b''
                    while True:
                        self.assertTrue(select.select([master], [], [], 8)[0])
                        text += os.read(master, 8192)
                        found = re.search(rb'SERVICE-MOCK ([0-9a-f]{8}).*REJECT \1\.', text)
                        if found:
                            break
                    for label in (b'retry.json', b'job_', b'image_sha256', b'service_sha256', b'loader_sha256'):
                        self.assertIn(label, text)
                    self.assertNotIn(b'never-reveal', text)
                    self.assertNotIn(str(self.base).encode(), text)
                    if waiting:
                        waiting(proc)
                    os.write(master, verb + b' ' + found[1] + b'\n')
                    output = proc.communicate(timeout=10)[0]
                    self.assertEqual(proc.returncode, rc, output)
                    return self.reply(output)
                finally:
                    if proc.poll() is None:
                        proc.kill()
        finally:
            os.close(master)
            os.close(slave)

    @staticmethod
    def replace(path, raw):
        path.chmod(0o600)
        path.write_bytes(raw)
        path.chmod(0o400)

    def change(self, name, fn):
        from a27_policy import digest
        from pilot_spec import canonical
        path = self.slot / name
        data = json.loads(path.read_bytes())['body']
        fn(data)
        self.replace(path, canonical(dict(body=data, sha256=digest(data))) + b'\n')
