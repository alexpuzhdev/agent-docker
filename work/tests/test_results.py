import hashlib
import json
import sys
from unittest.mock import patch

from fixture import WORK, line, terms
from live import LiveCase, cancel, pins

sys.path.insert(0, str(WORK))
import contract
import customer
import local_owner


def proof(body):
    raw = json.dumps(body, sort_keys=True, separators=(',', ':')).encode('ascii')
    return 'sha256-v1:' + hashlib.sha256(raw).hexdigest()


class ReportTest(LiveCase):
    def test_verified_bounded_result_survives_restart(self):
        running = self.running()
        self.assertEqual((running['effect'], running['stopped']), ('unknown', None))
        self.result(4, 'result_unavailable')
        self.step('done', 4)
        self.client = self.connect()
        snap = self.status()
        self.assertEqual((snap['state'], snap['outcome'], snap['effect'], snap['evidence']),
                         ('reported', 'done', 'completed', 'verified'))
        self.assertIs(snap['stopped'], True)
        self.assertNotIn('report', snap)
        self.result(4, 'stale_version')
        result = self.result(5)
        self.assertEqual(result['snapshot'], snap)
        self.assertIs(result['success'], True)
        report = result['report']
        self.assertLessEqual(len(json.dumps(report, separators=(',', ':')).encode()), 2048)
        self.assertEqual(report.pop('proof_digest'), proof(report))
        for key in ('task', 'digest', 'subject', 'epoch', 'target', 'instance', 'assignment', 'generation', 'fence'):
            self.assertEqual(report[key], self.bound[key])
        self.assertEqual(report['snapshot_ref'], self.submit['snapshot_ref'])
        self.assertEqual((report['check'], report['observed']), ('baseline', 10))
        self.assertEqual(self.client.result(self.query), self.receipt)
        self.assertEqual(self.client.result(self.submit), self.receipt)
        self.assertEqual(self.status(), snap)
        self.step('start', 5, 'invalid_transition')
        self.counts(1, 0)

    def non_success(self, outcome):
        self.running()
        self.step(outcome, 4)
        result = self.result(5)
        self.assertIs(result['success'], False)
        self.assertEqual(result['report']['outcome'], outcome)
        self.assertIsNone(result['report']['observed'])
        snap = result['snapshot']
        self.assertEqual((snap['state'], snap['outcome'], snap['evidence'], snap['effect']),
                         ('reported', outcome, 'reported', 'unknown'))
        self.step('done', 5, 'invalid_transition')

    def test_blocked(self):
        self.non_success('blocked')

    def test_failed(self):
        self.non_success('failed')

    def test_tampered_report_even_with_recomputed_hash(self):
        self.running()
        self.step('done', 4)
        original = self.sql('SELECT report FROM work_jobs')[0][0]
        report = json.loads(original)
        for field in report:
            bad = dict(report, **{field: 'foreign'})
            if field != 'proof_digest':
                del bad['proof_digest']
                bad['proof_digest'] = proof(bad)
            text = json.dumps(bad, separators=(',', ':'), sort_keys=True)
            self.sql('UPDATE work_jobs SET report=?', (text,))
            self.result(5, 'evidence_mismatch')
            self.client.call(dict(self.bound, method='status'), 'evidence_mismatch')
        for invalid in ('{' + '"token":"/private",' + original[1:], 'x' * 2049, None):
            self.sql('UPDATE work_jobs SET report=?', (invalid,))
            self.result(5, 'evidence_mismatch')
        self.sql('UPDATE work_jobs SET report=?', (original,))
        self.assertTrue(self.result(5)['success'])
        self.sql("UPDATE work_jobs SET decision_binding='foreign'")
        self.result(5, 'approval_required')

    def test_other_subject_and_wrong_target_never_receive_a_report(self):
        self.running()
        self.step('done', 4)
        other = self.connect(self.root / 'customer-b.cap')
        for changes in (dict(method='requestCancel', key='k', seen_version=5), dict(method='result', if_version=5),
                        dict(method='status')):
            request = dict(self.bound, **changes)
            other.call(request, 'forbidden')
            other.call(dict(request, subject=other.pins()['subject'], target='shared'), 'task_not_found')
            self.client.call(dict(request, target='shared'), 'task_not_found')
            self.client.call(dict(request, assignment='job_other'), 'binding_mismatch')
            self.client.call(dict(request, generation=3), 'stale_generation')
            self.client.call(dict(request, fence=6), 'stale_fence')
            self.client.call(dict(request, instance='ins_' + '0' * 32), 'wrong_instance')
        self.assertTrue(self.result(5)['success'])

    def test_recheck_before_start_delivery_and_disclosure(self):
        self.review()
        self.sql('UPDATE targets SET max_runtime_s=4')
        self.step('start', 2, 'unsupported_mode')
        self.sql('UPDATE targets SET max_runtime_s=5')
        self.step('start', 2)
        self.cap.chmod(0o640)
        self.step('deliver', 3, 'forbidden')
        self.cap.chmod(0o600)
        self.sql("UPDATE targets SET revision='r2'")
        self.step('deliver', 3, 'stale_revision')
        self.sql("UPDATE targets SET revision='r1'")
        self.step('deliver', 3)
        self.sql("UPDATE targets SET policy_rev='p2'")
        self.step('done', 4, 'stale_policy')
        self.sql("UPDATE targets SET policy_rev='p1'")
        self.step('done', 4)
        self.sql('UPDATE targets SET max_runtime_s=1')
        self.result(5, 'unsupported_mode')
        self.client.call(dict(self.bound, method='status'), 'unsupported_mode')
        self.sql('UPDATE targets SET max_runtime_s=5')
        self.assertTrue(self.result(5)['success'])
        self.step('revoke', 5)
        self.result(6, 'forbidden')
        self.assertEqual(self.status()['state'], 'revoked')
        self.sql('DELETE FROM targets')
        self.result(6, 'forbidden')
        self.client.call(self.query, 'forbidden')

    def test_superseded_generation_has_no_second_job(self):
        self.running()
        self.step('advance', 4)
        self.assertEqual(self.status()['state'], 'superseded')
        self.result(5, 'stale_generation')
        self.step('done', 5, 'stale_generation')
        self.client.call(cancel(self.bound), 'stale_generation')
        self.client.call(terms(pins(self.pins, generation=3, fence=8)), 'assignment_conflict')
        self.assertEqual(self.client.result(self.submit), self.receipt)
        self.assertEqual(self.client.result(self.query), self.receipt)
        self.counts(1, 0)
        self.assertEqual(self.sql('SELECT count(delivery) FROM work_jobs'), [(1,)])

    def test_new_generation_also_blocks_already_reported_evidence(self):
        self.running()
        self.step('done', 4)
        self.step('advance', 5)
        self.result(6, 'stale_generation')
        snap = self.status()
        self.assertEqual((snap['state'], snap['outcome'], snap['effect'], snap['evidence']),
                         ('superseded', None, 'completed', 'quarantined'))
        self.step('start', 6, 'stale_generation')
        self.counts(1, 0)

    def test_unknown_delivery_and_fence_drift_do_not_allow_redispatch(self):
        self.review()
        self.step('start', 2)
        self.step('start', 2, 'stale_version')
        self.step('lost', 3)
        self.client = self.connect()
        status = self.status()
        self.assertEqual((status['state'], status['effect'], status['stopped']), ('unknown', 'unknown', None))
        self.step('start', 4, 'invalid_transition')
        self.step('deliver', 4, 'invalid_transition')
        self.result(4, 'result_unavailable')
        self.client.call(terms(self.base), 'assignment_conflict')
        self.sql('UPDATE work_jobs SET current_fence=current_fence+1')
        self.step('deliver', 4, 'stale_fence')
        self.result(4, 'stale_fence')
        self.sql('UPDATE identity SET epoch=epoch+1')
        self.step('start', 4, 'stale_epoch')
        self.client.call(self.query, 'stale_epoch')
        self.counts(1, 0)

    def test_projection_and_runtime_deadline_before_each_effect(self):
        self.review()
        deadline = self.receipt['expires_at']
        with patch('time.time', return_value=deadline):
            with self.assertRaisesRegex(contract.Refusal, 'expired'):
                local_owner.fixture(self.root, self.task, 2, 'start')
        self.step('start', 2)
        with patch('time.time', return_value=deadline):
            with self.assertRaisesRegex(contract.Refusal, 'expired'):
                local_owner.fixture(self.root, self.task, 3, 'deliver')
        self.step('deliver', 3)
        running = self.status()
        with patch('time.time', return_value=running['run_before']):
            with self.assertRaisesRegex(contract.Refusal, 'expired'):
                local_owner.fixture(self.root, self.task, 4, 'done')
            request = contract.parse(line(dict(self.bound, method='status')))
            with self.cap.open('rb') as cap:
                snap = customer.handle(self.root, cap.fileno(), request)['result']
        self.assertEqual((snap['state'], snap['effect'], snap['stopped']), ('expired', 'unknown', None))
        self.assertEqual(self.status()['state'], 'expired')
        self.counts(1, 0)

    def test_expired_disclosure_is_not_a_new_acceptance(self):
        self.running()
        self.step('done', 4)
        request = dict(self.bound, method='result', if_version=5)
        with patch('time.time', return_value=self.receipt['expires_at']), self.cap.open('rb') as cap:
            with self.assertRaisesRegex(contract.Refusal, 'expired'):
                customer.handle(self.root, cap.fileno(), contract.parse(line(request)))
            status = contract.parse(line(dict(self.bound, method='status')))
            snap = customer.handle(self.root, cap.fileno(), status)['result']
        self.assertEqual((snap['state'], snap['effect'], snap['outcome']), ('expired', 'completed', None))
        self.assertEqual(self.client.result(self.submit), self.receipt)
        self.counts(1, 0)
