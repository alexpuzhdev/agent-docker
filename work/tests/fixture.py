"""Настоящий stdio-процесс стенда на временном каталоге каждого теста."""

from contextlib import closing
import hashlib
import json
from pathlib import Path
import select
import sqlite3
import subprocess
import sys
import tempfile
import unittest

WORK = Path(__file__).resolve().parents[1]
STAND = [sys.executable, '-I', '-B', str(WORK)]
VERSION = 'atrice.work/1.0'
DESCRIBE = {'contract': VERSION, 'method': 'describe'}


def line(body):
    return (json.dumps(body) + '\n').encode('utf-8')


def fingerprint(command):
    # Независимая клиентская реализация. Сервер выбирает поля по разрешённому списку.
    excluded = ('key', 'digest', 'trace', 'attempt')
    obj = {k: v for k, v in command.items() if k not in excluded}
    return 'sha256-v1:' + hashlib.sha256(json.dumps(obj, sort_keys=True, separators=(',', ':')).encode()).hexdigest()


class Client:
    def __init__(self, test, root, cap):
        self.test = test
        with cap.open('rb') as handle:
            fd = handle.fileno()
            self.proc = subprocess.Popen([*STAND, 'serve', root, str(fd)], pass_fds=(fd,),
                                         stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                         stderr=subprocess.PIPE, cwd=root, bufsize=0)
        self.expected_exit = 0
        test.addCleanup(self.close)

    def send(self, data):
        self.proc.stdin.write(data)
        self.proc.stdin.flush()

    def read(self):
        self.test.assertTrue(select.select([self.proc.stdout], [], [], 10)[0], 'no response')
        data = self.proc.stdout.readline()
        self.test.assertTrue(data.endswith(b'\n'))
        result = json.loads(data)
        self.test.assertEqual(result['contract'], VERSION)
        return result

    def call(self, body, error=None):
        self.send(body if isinstance(body, bytes) else line(body))
        reply = self.read()
        if error is not None:
            self.test.assertEqual(reply, {'ok': False, 'contract': VERSION, 'error': error})
        else:
            self.test.assertIs(reply['ok'], True, reply)
            for field in ('instance', 'epoch', 'subject'):
                if isinstance(body, dict) and field in body:
                    self.test.assertEqual(reply[field], body[field])
        return reply

    def result(self, body):
        return self.call(body)['result']

    def pins(self, target='sample'):
        info = self.call(DESCRIBE)
        return dict(contract=VERSION, instance=info['instance'], epoch=info['epoch'],
                    subject=info['subject'], target=target)

    def close(self):
        if self.proc.stdin.closed:
            return
        with self.proc as proc:
            proc.stdin.close()
            try:
                self.test.assertEqual(proc.wait(timeout=10), self.expected_exit)
            except subprocess.TimeoutExpired:
                proc.kill()
                raise
            self.test.assertEqual(proc.stderr.read(), b'')
            if not proc.stdout.closed:
                self.test.assertEqual(proc.stdout.read(), b'')


def terms(pins):
    return dict(pins, method='prepare', capability='synthetic.check', profile='synthetic',
                network='deny', effects=[], policy_rev='p1', input={'case': 'baseline', 'revision': 'r1'},
                limits={'runtime_s': 2, 'model_calls': 0, 'delegations': 0})


def command(client, pins, key='sdk.1-A_', **changes):
    request = dict(terms(pins), **changes)
    submit = dict(request, method='submit', key=key, **client.result(request))
    client.test.assertEqual(fingerprint(submit), submit['digest'])
    return submit


def lookup(pins, submit):
    return dict(pins, method='lookup', key=submit['key'], digest=submit['digest'])


class StandCase(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name) / 'private-stand'
        self.db = self.root / 'atrice-work.db'
        self.cap = self.root / 'customer-a.cap'
        subprocess.run([*STAND, 'init', self.root], check=True, timeout=10)
        self.client = self.connect()
        self.pins = self.client.pins()

    def connect(self, cap=None):
        return Client(self, self.root, cap or self.cap)

    def sql(self, statement, args=()):
        # Только собственная временная база теста. Имитация отказа/отзыва владельцем.
        with closing(sqlite3.connect(self.db)) as db, db:
            return db.execute(statement, args).fetchall()

    def counts(self, tasks, projections):
        self.assertEqual(self.sql('SELECT (SELECT count(*) FROM tasks), (SELECT count(*) FROM projections)'),
                         [(tasks, projections)])
