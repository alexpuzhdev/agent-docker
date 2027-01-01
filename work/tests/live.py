"""Клиент расширения и отдельный терминал владельца. Подмены часов в процессах нет."""

import errno
import hashlib
import json
import os
import pty
import re
import select
import subprocess
import time

from fixture import DESCRIBE, STAND, StandCase, command

EXTENSION = 'lifecycle/1'
DISCOVER = dict(DESCRIBE, extension=EXTENSION)


def tty(args, reply='APPROVE', during=None):
    master, slave = pty.openpty()
    try:
        with subprocess.Popen(args, stdin=slave, stdout=slave, stderr=slave) as proc:
            os.close(slave)
            slave = None
            data = b''
            answered = False
            limit = time.monotonic() + 20
            try:
                while True:
                    if not select.select([master], [], [], max(0, limit - time.monotonic()))[0]:
                        raise TimeoutError('terminal did not exit')
                    try:
                        chunk = os.read(master, 4096)
                    except OSError as exc:
                        if exc.errno != errno.EIO:
                            raise
                        break
                    if not chunk:
                        break
                    data += chunk
                    challenge = re.search(rb'APPROVE ([a-f0-9]{8}),.*REJECT \1\.', data)
                    if challenge and not answered:
                        if during:
                            during()
                        os.write(master, reply.encode() + b' ' + challenge[1] + b'\n')
                        answered = True
                return proc.wait(timeout=5), data.decode().replace('\r', '')
            finally:
                if proc.poll() is None:
                    proc.kill()
    finally:
        if slave is not None:
            os.close(slave)
        os.close(master)


def pins(base, name='job_replay', generation=2, fence=7):
    return dict(base, extension=EXTENSION, assignment=name, generation=generation, fence=fence)


def live_task(client, base, key='sdk.submit.1'):
    submit = command(client, base, key, limits=dict(runtime_s=5, model_calls=0, delegations=0))
    receipt = client.result(submit)
    bound = dict(base, task=receipt['task'], digest=submit['digest'])
    return submit, receipt, bound


def cancel(bound, seen=1, key='sdk.cancel.1'):
    return dict(bound, method='requestCancel', seen_version=seen, key=key)


def cancel_lookup(base, intent):
    obj = {k: v for k, v in intent.items() if k not in ('key', 'trace', 'attempt')}
    raw = json.dumps(obj, separators=(',', ':'), sort_keys=True).encode('ascii')
    return dict(base, method='lookup', for_method='requestCancel', key=intent['key'],
                digest='sha256-v1:' + hashlib.sha256(raw).hexdigest())


class LiveCase(StandCase):
    def setUp(self):
        super().setUp()
        self.base = pins(self.pins)
        self.submit, self.receipt, self.bound = live_task(self.client, self.base)
        self.task = self.bound['task']
        self.query = dict(self.base, key=self.submit['key'], method='lookup', for_method='submit',
                          digest=self.submit['digest'])

    def status(self, **changes):
        return self.client.result(dict(dict(self.bound, method='status'), **changes))

    def result(self, version, error=None):
        response = self.client.call(dict(self.bound, method='result', if_version=version), error)
        return response.get('result')

    def review(self, reply='APPROVE', error=None, during=None):
        rc, output = tty([*STAND, 'review', self.root, self.task], reply, during)
        self.assertEqual(rc, int(bool(error)), output)
        if error:
            self.assertIn(error, output)
            return
        self.assertIn(self.submit['digest'], output)
        self.assertIn(self.task, output)
        self.assertNotIn(str(self.root), output)
        return self.status()

    def step(self, action, version, error=None):
        proc = subprocess.run([*STAND, 'fixture', self.root, self.task, str(version), action],
                              timeout=10, capture_output=True, text=True)
        if error:
            self.assertNotEqual(proc.returncode, 0)
            self.assertEqual(proc.stderr.strip(), error)
            self.assertEqual(proc.stdout, '')
            return
        self.assertEqual(proc.returncode, 0, proc.stderr)
        event = json.loads(proc.stdout)
        self.assertEqual(event['task'], self.task)
        self.assertEqual(event['version'], version + 1)
        return event

    def running(self):
        self.assertEqual(self.review()['state'], 'accepted')
        self.assertEqual(self.step('start', 2)['state'], 'dispatching')
        self.assertEqual(self.step('deliver', 3)['state'], 'running')
        return self.status()
