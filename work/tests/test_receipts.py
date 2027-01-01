from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
import json
import sqlite3
import subprocess
import threading
import time

from fixture import (STAND, VERSION, WORK, StandCase, command,
                     line, lookup, terms)


class ReceiptTest(StandCase):
    def test_demo_entry_point(self):
        run = subprocess.run([*STAND[:3], WORK / 'demo.py'], cwd=self.root, timeout=20,
                             capture_output=True, check=True)
        self.assertEqual(run.stderr, b'')
        result = json.loads(run.stdout)
        self.assertEqual(result['contract'], VERSION)
        self.assertEqual(result['confirmed_by'], ['lookup', 'submit', 'status'])
        self.assertIs(result['reply_lost'], True)
        self.assertIs(result['synthetic'], True)
        self.assertEqual((result['state'], result['effect']), ('accepted', 'not_started'))

    def test_loss_after_commit_restart_and_key_space(self):
        key = 'K.' + 'a' * 125 + 'x'
        req = command(self.client, self.pins, key)
        query = lookup(self.pins, req)
        self.client.call(query, 'not_found')
        self.client.proc.stdout.close()
        self.client.expected_exit = 1
        self.client.send(line(dict(req, trace='tx.1', attempt=1)))
        self.client.close()
        self.counts(1, 0)
        new = self.connect()
        self.assertEqual(new.pins(), self.pins)
        receipt = new.result(query)
        self.assertEqual(receipt['digest'], req['digest'])
        self.assertRegex(receipt['task'], r'^task_[a-f0-9]{32}$')
        self.assertEqual(receipt, dict(task=receipt['task'], target='sample', digest=req['digest'],
                                       at=receipt['at'], version=1, state='accepted', synthetic=True,
                                       effect='not_started', outcome=None, operator_required=False))
        self.assertLessEqual(receipt['at'], time.time())
        retry = dict(reversed(list(req.items())), trace='other', attempt=2)
        self.assertEqual(new.result(retry), receipt)
        self.assertEqual(new.result(dict(self.pins, method='status', task=receipt['task'])), receipt)
        self.counts(1, 0)
        # Внутренний идентификатор задачи не получается усечением внешнего ключа.
        other = command(new, self.pins, key[:-1] + 'y')
        self.assertNotEqual(new.result(other)['task'], receipt['task'])
        self.counts(2, 0)
        self.assertNotIn(key.encode(), self.db.read_bytes())

    def test_conflicting_digests_and_single_use(self):
        first = command(self.client, self.pins)
        second = command(self.client, self.pins, input={'revision': 'r1', 'case': 'replay'})
        self.assertNotEqual(first['digest'], second['digest'])
        saved = self.client.result(first)
        for request in (second, lookup(self.pins, second), dict(first, digest=second['digest']),
                        dict(first, expires_at=first['expires_at'] + 1),
                        dict(first, limits=dict(first['limits'], runtime_s=3)),
                        dict(first, input=second['input']), dict(first, target='shared'),
                        dict(first, policy_rev='p2'), dict(first, profile='live')):
            self.client.call(request, 'key_conflict')
        self.client.call(dict(first, key='fresh'), 'invalid_projection')
        self.assertEqual(self.client.result(first), saved)
        self.counts(1, 1)
        self.client.result(dict(second, key='fresh'))
        self.counts(2, 0)

    def test_different_keys_cannot_consume_one_projection(self):
        req = command(self.client, self.pins)
        claims = [dict(req, key=str(i)) for i in range(8)]
        answers = self.race(claims)
        self.assertEqual(sum(r['ok'] for r in answers), 1)
        self.assertEqual([r['error'] for r in answers if not r['ok']], ['invalid_projection'] * 7)
        self.counts(1, 0)

    def race(self, bodies):
        clients = [self.connect() for _ in bodies]
        for client in clients:
            self.assertEqual(client.pins(), self.pins)
        barrier = threading.Barrier(len(clients), timeout=10)

        def invoke(client, req):
            barrier.wait()
            client.send(line(req))
            return client.read()

        with ThreadPoolExecutor(max_workers=len(clients)) as pool:
            return list(pool.map(invoke, clients, bodies))

    def test_concurrent_replays_and_conflicting_intents(self):
        a, b = [command(self.client, self.pins) for _ in range(2)]
        answers = self.race([dict(req, attempt=i + 1) for i, req in enumerate([a, b] * 4)])
        winner = [r['result'] for r in answers if r['ok']]
        self.assertEqual(len(winner), 4)
        self.assertEqual(winner, [winner[0]] * 4)
        self.assertEqual([r['error'] for r in answers if not r['ok']], ['key_conflict'] * 4)
        self.counts(1, 1)
        original = a if winner[0]['digest'] == a['digest'] else b
        self.assertEqual(self.client.result(lookup(self.pins, original)), winner[0])

    def test_failed_insert_rolls_back_consumption_and_redacts_storage_errors(self):
        req = command(self.client, self.pins)
        self.sql("""CREATE TRIGGER fault BEFORE INSERT ON tasks BEGIN
                    SELECT RAISE(ABORT, '/tmp/secret/vm-27 customer-a.cap'); END""")
        self.client.call(req, 'unavailable')
        self.counts(0, 1)
        self.sql('DROP TRIGGER fault')
        self.client.call(lookup(self.pins, req), 'not_found')
        saved = self.client.result(req)
        self.counts(1, 0)
        self.assertEqual(saved, self.client.result(lookup(self.pins, req)))

    def test_unknown_is_not_absence_even_with_live_receiver(self):
        req = command(self.client, self.pins)
        query = lookup(self.pins, req)
        saved = self.client.result(req)
        with closing(sqlite3.connect(self.db)) as locker:
            locker.execute('BEGIN EXCLUSIVE')
            self.client.call(query, 'unavailable')
        missing = self.db.with_suffix('.missing')
        self.db.rename(missing)
        self.client.call(query, 'unavailable')
        self.assertFalse(self.db.exists())
        run = subprocess.run([*STAND, 'init', self.root], capture_output=True, timeout=10)
        self.assertNotEqual(run.returncode, 0)
        self.assertNotIn(str(self.root).encode(), run.stderr)
        self.assertFalse(self.db.exists())
        missing.rename(self.db)
        self.sql('PRAGMA user_version=2')
        self.client.call(query, 'unavailable')
        self.sql('PRAGMA user_version=1')
        self.assertEqual(self.client.result(query), saved)
        self.counts(1, 0)
