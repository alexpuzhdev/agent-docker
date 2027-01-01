from concurrent.futures import ThreadPoolExecutor
import threading

from fixture import line
from live import LiveCase, cancel, cancel_lookup


class CancellationTest(LiveCase):
    def test_cancel_lost_reply_restart_and_explicit_stop(self):
        req = cancel(self.bound)
        lookup = cancel_lookup(self.base, req)
        self.client.call(lookup, 'not_found')
        self.client.proc.stdout.close()
        self.client.expected_exit = 1
        self.client.send(line(dict(req, attempt=1, trace='wire.1')))
        self.client.close()
        self.client = self.connect()
        ack = self.client.result(lookup)
        self.assertEqual(ack['digest'], lookup['digest'])
        self.assertEqual(ack['submit_digest'], self.submit['digest'])
        self.assertEqual((ack['intent'], ack['disposition']), ('recorded', 'pending'))
        self.assertNotIn('stopped', ack)
        self.assertEqual(self.client.result(dict(req, attempt=2, trace='wire.2')), ack)
        pending = self.status()
        self.assertEqual((pending['state'], pending['stopped'], pending['cancel']),
                         ('cancel_pending', None, 'pending'))
        self.result(2, 'result_unavailable')
        self.step('stop', 2)
        self.client = self.connect()
        snap = self.status()
        self.assertEqual((snap['state'], snap['stopped'], snap['effect'], snap['cancel']),
                         ('cancelled', True, 'not_started', 'confirmed'))
        self.assertEqual(self.client.result(lookup), ack)
        self.assertEqual(self.client.result(req), ack)
        self.assertEqual(self.client.result(self.query), self.receipt)
        self.step('start', 3, 'already_terminal')
        self.sql("UPDATE work_jobs SET stop_proof='foreign'")
        self.client.call(dict(self.bound, method='status'), 'evidence_mismatch')
        self.counts(1, 0)

    def test_key_and_binding_conflicts(self):
        intent = cancel(self.bound)
        self.client.call(cancel(self.bound, key=self.submit['key']), 'key_conflict')
        self.client.call(cancel(self.bound, seen=2), 'stale_version')
        for name, value, code in [('generation', 3, 'stale_generation'), ('fence', 8, 'stale_fence'),
                                  ('assignment', 'job_foreign', 'binding_mismatch'),
                                  ('digest', 'sha256-v1:' + '0' * 64, 'binding_mismatch'),
                                  ('task', 'task_' + 'a' * 32, 'task_not_found')]:
            self.client.call(dict(intent, **{name: value}), code)
        self.assertEqual(self.status()['version'], 1)
        self.client.result(intent)
        self.client.call(dict(intent, seen_version=2), 'key_conflict')
        self.client.call(dict(intent, key='new'), 'cancel_exists')
        self.client.call(dict(self.submit, key=intent['key']), 'key_conflict')
        query = cancel_lookup(self.base, intent)
        self.client.call(dict(query, digest=self.submit['digest']), 'key_conflict')
        self.client.call(dict(query, for_method='submit'), 'key_conflict')
        self.client.call(dict(self.query, for_method='requestCancel'), 'key_conflict')
        self.assertEqual(self.sql('SELECT count(*) FROM work_cancels'), [(1,)])

    def test_atomic_cancel_and_concurrent_replays(self):
        intent = cancel(self.bound)
        self.sql("""CREATE TRIGGER abort_stop BEFORE UPDATE ON work_jobs
                    BEGIN SELECT RAISE(ABORT, 'hidden/private/path'); END""")
        self.client.call(intent, 'unavailable')
        self.client.call(cancel_lookup(self.base, intent), 'not_found')
        self.assertEqual(self.status()['version'], 1)
        self.sql('DROP TRIGGER abort_stop')
        peers = [self.connect() for _ in range(6)]
        for peer in peers:
            peer.pins()
        barrier = threading.Barrier(len(peers), timeout=10)

        def invoke(peer):
            barrier.wait()
            return peer.result(intent)

        with ThreadPoolExecutor(max_workers=len(peers)) as pool:
            results = list(pool.map(invoke, peers))
        self.assertEqual(results, [results[0]] * len(peers))
        self.assertEqual(self.status()['version'], 2)
        self.assertEqual(self.sql('SELECT count(*) FROM work_cancels'), [(1,)])
        self.counts(1, 0)

    def test_cancel_blocks_delivery_without_claiming_stop(self):
        self.review()
        self.step('start', 2)
        self.step('stop', 3, 'invalid_transition')
        self.client.result(cancel(self.bound))
        self.step('deliver', 4, 'invalid_transition')
        self.step('done', 4, 'invalid_transition')
        self.assertIsNone(self.status()['stopped'])
        self.step('stop', 4)
        self.assertEqual(self.status()['state'], 'cancelled')
        self.assertEqual(self.sql('SELECT delivered_at FROM work_jobs'), [(None,)])

    def test_pending_intent_and_a_timestamp_are_not_a_stop_confirmation(self):
        self.client.result(cancel(self.bound))
        self.sql('UPDATE work_jobs SET stopped_at=changed_at')
        self.client.call(dict(self.bound, method='status'), 'evidence_mismatch')
        self.result(2, 'result_unavailable')

    def test_lost_guest_keeps_pending_intent_until_stop_confirmation(self):
        self.running()
        self.client.result(cancel(self.bound, seen=4))
        self.step('lost', 5)
        self.client = self.connect()
        snap = self.status()
        self.assertEqual((snap['state'], snap['effect'], snap['cancel'], snap['stopped']),
                         ('unknown', 'unknown', 'pending', None))
        self.result(6, 'result_unavailable')
        self.step('stop', 6)
        final = self.status()
        self.assertEqual((final['state'], final['effect'], final['stopped']), ('cancelled', 'unknown', True))
        self.assertEqual(self.client.result(self.submit), self.receipt)
        self.counts(1, 0)

    def test_report_racing_pending_intent_is_quarantined(self):
        self.running()
        ack = self.client.result(cancel(self.bound))
        self.step('done', 5)
        snap = self.status()
        self.assertEqual((snap['state'], snap['effect'], snap['outcome'], snap['stopped']),
                         ('cancel_late', 'completed', None, True))
        self.assertEqual((snap['cancel'], snap['evidence']), ('late', 'quarantined'))
        self.assertEqual(self.client.result(cancel(self.bound)), ack)
        self.result(6, 'result_unavailable')
        self.step('stop', 6, 'already_terminal')

    def test_late_intent_cannot_turn_into_success_or_undo_a_completed_effect(self):
        self.running()
        self.step('done', 4)
        ack = self.client.result(cancel(self.bound, seen=2))
        self.assertEqual(ack['disposition'], 'late')
        self.result(5, 'stale_version')
        self.result(6, 'result_unavailable')
        snap = self.status()
        self.assertEqual((snap['effect'], snap['cancel'], snap['evidence']), ('completed', 'late', 'quarantined'))
        self.assertIsNone(snap['outcome'])
        self.assertEqual(self.client.result(self.submit), self.receipt)
        self.counts(1, 0)
