"""Настоящий локальный процесс, разовое решение, прерывание и восстановление."""

import json
import subprocess
import time
from unittest.mock import patch

from pilot_helpers import PilotTest
import pilot_lab as lab
import pilot_review as review
from pilot_spec import Denied, canonical, original, sha


class RehearsalTest(PilotTest):
    def test_operator_then_one_worker_then_read_only_recovery(self):
        before = original()

        def while_reviewing():
            state = self.call('recover', self.run_dir, rc=3)
            self.assertEqual(state['state'], 'waiting')
            self.assertFalse(state['retry'])
            self.assertNotIn('report', state)

        result = self.terminal(during=while_reviewing)
        self.assertEqual(result['state'], 'verified')
        self.assertFalse(result['residue'])
        self.assertFalse(result['retry'])
        self.assertEqual(result['report']['passed_after'], 6)
        self.assertEqual(before, original())
        self.assertEqual([p.name for p in self.run_dir.iterdir()], [lab.JOURNAL])
        receipt = self.run_dir / lab.JOURNAL
        self.assertEqual(receipt.stat().st_mode & 0o777, 0o600)
        first = receipt.stat().st_mtime_ns
        self.assertEqual(self.call('recover', self.run_dir), result)
        self.assertEqual(receipt.stat().st_mtime_ns, first)
        with patch.object(lab, 'terminal'), patch.object(lab, 'run_once') as worker:
            with self.assertRaises(FileExistsError):
                lab.rehearse(self.run_dir)
            worker.assert_not_called()
        (self.run_dir / 'orphan').touch()
        self.assertEqual(self.call('recover', self.run_dir, rc=3)['error'], 'unexpected_residue')

    def test_rejection_and_unapproved_input_do_not_create_a_worker(self):
        result = self.terminal('REJECT', 3)
        self.assertEqual(result['state'], 'rejected')
        self.assertEqual(self.call('recover', self.run_dir, rc=3), result)
        self.run_dir = self.base / 'second'
        self.assertEqual(self.terminal('APPROVE', 3)['error'], 'no_decision')
        self.assertEqual(self.call('recover', self.run_dir, rc=3)['state'], 'waiting')
        self.run_dir = self.base / 'pipe'
        self.assertEqual(self.call('rehearse', self.run_dir, data=b'REHEARSE 12345678\n', rc=3)['error'],
                         'tty_required')
        self.assertFalse(self.run_dir.exists())

    def test_no_success_after_tampering_even_with_new_checksum(self):
        self.terminal()
        path = self.run_dir / lab.JOURNAL
        base = path.read_bytes()
        for field in ('proposal', 'passed_after', 'tests_sha256'):
            data = json.loads(base)
            del data['receipt_sha256']
            data['report'][field] = 'never-reveal'
            path.write_bytes(canonical(dict(data, receipt_sha256=sha(canonical(data)))))
            self.assertEqual(self.call('recover', self.run_dir, rc=3)['error'], 'invalid_receipt')
        path.write_bytes(base)
        path.chmod(0o644)
        self.assertEqual(self.call('recover', self.run_dir, rc=3)['error'], 'private_state_required')
        path.chmod(0o600)
        (self.base / 'second').hardlink_to(path)
        self.assertEqual(self.call('recover', self.run_dir, rc=3)['error'], 'invalid_receipt')
        path.unlink()
        path.symlink_to(self.base / 'second')
        self.assertNotIn('report', self.call('recover', self.run_dir, rc=3))

    def test_recovery_cannot_extend_the_deadline(self):
        self.terminal()
        data = json.loads((self.run_dir / lab.JOURNAL).read_bytes())
        for timestamp in (data['card']['issued_at'] - 1, data['card']['expires_at']):
            with patch.object(lab.time, 'time', return_value=timestamp):
                reply = lab.recover(self.run_dir)
                self.assertEqual(reply['state'], 'expired')
                self.assertNotIn('report', reply)

    def test_untrusted_or_nonfresh_parent_denied(self):
        with patch.object(lab, 'terminal'), patch.object(lab, 'decide') as prompt:
            self.base.chmod(0o755)
            with self.assertRaisesRegex(Denied, 'private_state_required'):
                lab.rehearse(self.run_dir)
            self.base.chmod(0o700)
            self.run_dir.symlink_to(self.base)
            with self.assertRaisesRegex(Denied, 'private_state_required'):
                lab.rehearse(self.run_dir)
            with self.assertRaisesRegex(Denied, 'private_state_required'):
                lab.rehearse(lab.HERE / 'new')
            prompt.assert_not_called()

    def test_expiration_or_card_drift_before_launch(self):
        now = int(time.time())
        with patch.object(lab, 'terminal'), patch.object(lab, 'decide', return_value=True), \
                patch.object(lab, 'run_once') as worker:
            with patch.object(lab.time, 'time', side_effect=[now, now + 60]):
                with self.assertRaisesRegex(Denied, 'decision_timeout'):
                    lab.rehearse(self.run_dir)
            with patch.object(lab.time, 'time', side_effect=[now, now, now + 71]):
                with self.assertRaisesRegex(Denied, 'expired'):
                    lab.rehearse(self.base / 'next')
            card = lab.identity('lab_' + 'e' * 32, now)
            with patch.object(lab, 'identity', side_effect=[card, dict(card, worker_sha256='f' * 64)]):
                with self.assertRaisesRegex(Denied, 'plan_changed'):
                    lab.rehearse(self.base / 'drift')
            worker.assert_not_called()

    def test_worker_failure_or_timeout_keeps_unknown_intent(self):
        for i, error in enumerate((subprocess.TimeoutExpired('fixture', 5), OSError('never-reveal'))):
            path = self.base / str(i)
            with patch.object(lab, 'terminal'), patch.object(lab, 'decide', return_value=True), \
                    patch.object(lab.subprocess, 'run', side_effect=error) as worker:
                with self.assertRaises(type(error)):
                    lab.rehearse(path)
                opts = worker.call_args.kwargs
                self.assertEqual(opts['env'], {})
                self.assertTrue(opts['close_fds'])
                self.assertFalse(opts.get('shell'))
                self.assertEqual(opts['timeout'], 5)
                self.assertEqual(opts['stderr'], subprocess.DEVNULL)
                result = lab.recover(path)
                self.assertEqual(result['state'], 'unknown')
                self.assertFalse(result['retry'])
                self.assertFalse(result['residue'])
                self.assertNotIn('report', result)
                self.assertEqual(worker.call_count, 1)

    def test_lost_confirmation_after_local_effect_cannot_release_a_patch(self):
        real = lab.persist

        def interrupt(fd, data):
            if data['state'] == 'verified':
                raise OSError('simulated crash after cleanup')
            real(fd, data)

        with patch.object(lab, 'terminal'), patch.object(lab, 'decide', return_value=True), \
                patch.object(lab, 'persist', side_effect=interrupt):
            with self.assertRaises(OSError):
                lab.rehearse(self.run_dir)
        after = self.call('recover', self.run_dir, rc=3)
        self.assertEqual(after['state'], 'unknown')
        self.assertNotIn('report', after)
        self.assertFalse(after['retry'])

    def test_missing_seccomp_is_not_a_fallback(self):
        with patch.object(lab, 'terminal'), patch.object(lab, 'decide', return_value=True), \
                patch.object(lab.subprocess, 'run', return_value=subprocess.CompletedProcess([], 70)):
            with self.assertRaisesRegex(Denied, 'sealed_worker_failed'):
                lab.rehearse(self.run_dir)
        self.assertEqual(lab.recover(self.run_dir)['state'], 'unknown')

    def test_late_success_is_quarantined_and_copy_cleaned(self):
        with patch.object(lab, 'terminal'), patch.object(lab, 'decide', return_value=True), \
                patch.object(lab.time, 'monotonic', side_effect=[1, 1, 1, 1, 6]):
            with self.assertRaisesRegex(Denied, 'worker_timeout'):
                lab.rehearse(self.run_dir)
        after = lab.recover(self.run_dir)
        self.assertEqual(after['state'], 'unknown')
        self.assertFalse(after['residue'])
        self.assertNotIn('report', after)

    def test_prompt_times_out_without_consuming_a_decision(self):
        card = dict(lab.identity('lab_' + 'f' * 32, 100), **lab.plan())
        with patch.object(review, 'terminal'), patch.object(review.select, 'select', return_value=([], [], [])), \
                patch.object(review.os, 'read') as read, patch.object(review.sys, 'stderr'):
            with self.assertRaisesRegex(Denied, 'decision_timeout'):
                review.decide(card, rehearsal=True)
            read.assert_not_called()
