from concurrent.futures import ThreadPoolExecutor
import json
import subprocess
import threading

from fixture import STAND, WORK, command
from live import DISCOVER, LiveCase, cancel, tty


class HumanTest(LiveCase):
    def test_public_demo_in_real_terminal(self):
        for flags in ([], ['--cancel']):
            rc, out = tty([*STAND[:3], WORK / 'lifecycle_demo.py', *flags])
            self.assertEqual(rc, 0, out)
            final = json.loads(out.strip().splitlines()[-1])
            if flags:
                pending = json.loads(out.strip().splitlines()[-2])
                self.assertEqual((pending['state'], pending['stopped']), ('cancel_pending', None))
                self.assertEqual((final['state'], final['stopped']), ('cancelled', True))
            else:
                self.assertIs(final['success'], True)
                self.assertEqual(final['report']['observed'], 3)

    def test_operator_is_outside_customer_protocol(self):
        info = self.client.result(DISCOVER)
        self.assertEqual(info['methods'], ['describe', 'prepare', 'submit', 'lookup', 'status',
                                           'requestCancel', 'result'])
        self.assertEqual(info['approval'], 'local_human')
        for method in ('approve', 'reject', 'grant', 'resolve', 'release_session', 'manager', 'fixture',
                       'review', 'shell', 'report', 'start', 'deliver', 'done', 'stop', 'revoke'):
            self.client.call(dict(DISCOVER, method=method), 'unsupported_method')
        self.client.call(dict(self.submit, approved=True), 'invalid_request')
        self.client.call(dict(self.submit, extension='lifecycle/2'), 'unsupported_extension')
        proc = subprocess.run([*STAND, 'review', self.root, self.task], input=b'APPROVE\n',
                              capture_output=True, timeout=10)
        self.assertNotEqual(proc.returncode, 0)
        self.assertEqual(proc.stderr.strip(), b'tty_required')
        self.step('start', 1, 'approval_required')
        self.review('YES', 'no_decision')
        self.assertEqual(self.status()['state'], 'awaiting_operator')
        self.result(1, 'result_unavailable')

    def test_explicit_rejection_is_terminal(self):
        rejected = self.review('REJECT')
        self.assertEqual((rejected['state'], rejected['effect']), ('rejected', 'not_started'))
        self.review(error='stale_version')
        self.step('start', 2, 'already_terminal')
        self.client.call(cancel(self.bound), 'already_terminal')
        self.result(2, 'result_unavailable')
        self.assertEqual(self.client.result(self.submit), self.receipt)
        self.assertEqual(self.client.result(self.query), self.receipt)
        self.assertEqual(self.status(), rejected)

    def test_cancel_while_owner_reads_card(self):
        self.review(error='stale_version', during=lambda: self.client.result(cancel(self.bound)))
        self.assertEqual(self.status()['state'], 'cancel_pending')
        self.step('start', 2, 'approval_required')
        self.assertEqual(self.sql('SELECT decision, delivery FROM work_jobs'), [(None, None)])

    def test_competing_starts_issue_one_delivery(self):
        self.review()
        barrier = threading.Barrier(4, timeout=10)

        def start(_):
            barrier.wait()
            return subprocess.run([*STAND, 'fixture', self.root, self.task, '2', 'start'],
                                  capture_output=True, text=True, timeout=10)

        with ThreadPoolExecutor(max_workers=4) as pool:
            responses = list(pool.map(start, range(4)))
        self.assertEqual(sum(p.returncode == 0 for p in responses), 1)
        self.assertEqual([p.stderr.strip() for p in responses if p.returncode], ['stale_version'] * 3)
        self.assertEqual((self.status()['state'], self.status()['version']), ('dispatching', 3))
        self.assertEqual(self.sql('SELECT count(delivery) FROM work_jobs'), [(1,)])

    def test_recheck_scope_during_prompt(self):
        self.review(error='stale_policy', during=lambda: self.sql("UPDATE targets SET policy_rev='p2'"))
        self.assertEqual(self.sql('SELECT decision FROM work_jobs'), [(None,)])
        self.client.call(self.submit, 'stale_policy')

    def test_legacy_receipts_survive_and_cannot_be_reinterpreted(self):
        old = command(self.client, self.pins, 'old.key')
        saved = self.client.result(old)
        self.assertEqual(saved['state'], 'accepted')
        self.client.call(dict(self.pins, method='status', task=self.task), 'extension_mismatch')
        self.client.call(dict(self.bound, method='status', task=saved['task']), 'extension_mismatch')
        self.client.call(dict(self.submit, key=old['key']), 'key_conflict')
        self.assertEqual(self.connect().result(old), saved)
        self.counts(2, 0)
