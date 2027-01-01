"""Ручная карточка, граница полномочий и устойчивые записи службы."""

import json
import os
import shutil
import subprocess
from unittest.mock import patch

from service_helpers import COMMAND, ENV, SERVICE, ServiceCase, ledger, mock, supervisor
import a27_policy as policy
from pilot_spec import Denied


class ServiceEntryTest(ServiceCase):
    def test_one_local_decision_one_verified_delivery_and_replay(self):
        start = self.enroll()
        self.assertEqual((start['state'], start['retry']), ('offered', False))

        def inspect(proc):
            pending = self.service('status', self.run_dir, rc=3)
            self.assertEqual((pending['state'], pending['effect']), ('waiting', 'not_started'))
            self.assertEqual(self.service('reconcile', self.run_dir, rc=3)['error'], 'controller_busy')
            self.assertFalse((self.slot / ledger.BURN).exists())

        done = self.client(waiting=inspect)
        self.assertEqual((done['state'], done['effect'], done['retry']), ('verified', 'completed', False))
        self.assertEqual(start['assignment'], done['assignment'])
        self.assertTrue(done['stopped'] and done['cleaned'])
        self.assertEqual(done['report']['passed_after'], 6)
        self.assertEqual(done['report']['failed_before'], [503])
        self.assertEqual(self.service('status', self.run_dir), done)
        self.assertEqual(self.service('reconcile', self.run_dir), done)
        self.assertEqual(self.service('enroll', self.run_dir, rc=3)['error'], 'already_reserved')
        with self.assertRaisesRegex(Denied, 'assignment_consumed'):
            self.simulate()
        for path in self.slot.iterdir():
            self.assertNotIn(b'never-reveal', path.read_bytes())
            self.assertNotIn(b'--- a/retry.json', path.read_bytes())

    def test_disabled_closed_commands_no_customer_inputs_or_env_override(self):
        plan = self.service('plan')
        self.assertEqual(plan['service_sha256'], policy.digest(plan['recipe']))
        self.assertFalse(plan['recipe']['physical_dispatch'])
        self.assertEqual(plan['recipe']['loader_sha256'], self.call('loader-plan')['loader_sha256'])
        self.assertEqual(self.service('check', rc=3)['state'], 'blocked')
        self.assertFalse(self.slot.exists())
        for args in (('exec',), ('start',), ('launch',), ('approve',), ('grant',), ('host',),
                     ('simulate', self.run_dir, '--yes'), ('simulate', '--agent'),
                     ('simulate', self.run_dir, '-nic', 'user'), ('plan', 'extra'),
                     ('withdraw', self.run_dir, '--pid', '2'), ('ubuntu-check', '--run')):
            self.assertEqual(self.service(*args, rc=2)['error'], 'usage')
        other = subprocess.run([COMMAND[0], '-B', '-S', SERVICE, 'plan'], capture_output=True,
                               cwd=self.base, timeout=10, env=ENV)
        self.assertEqual(other.returncode, 2)
        self.assertFalse(json.loads(other.stdout)['pilot_ready'])
        self.enroll()
        for data in (b'SERVICE-MOCK 11223344\n', b'{"approved":true}\n'):
            self.assertEqual(self.service('simulate', self.run_dir, data=data, rc=3)['error'], 'tty_required')
        self.assertEqual(self.service('status', self.run_dir)['state'], 'offered')

    def test_explicit_rejection_and_old_prompt_cannot_authorize(self):
        self.enroll()
        self.assertEqual(self.client(b'REJECT', 3)['state'], 'rejected')
        with self.assertRaisesRegex(Denied, 'assignment_consumed'):
            self.simulate()
        self.prepare(self.base / 'next')
        self.enroll()
        self.assertEqual(self.client(b'SIMULATE', 3)['error'], 'no_decision')
        self.assertEqual(self.service('reconcile', self.run_dir, rc=3)['state'], 'abandoned')
        self.assertFalse((self.slot / ledger.BURN).exists())

    def test_early_withdrawal_closes_card_and_late_withdrawal_withholds_result(self):
        self.enroll()
        notices = []

        def withdraw(proc):
            for _ in range(2):
                notices.append(self.service('withdraw', self.run_dir))
            self.assertEqual(notices[0], notices[1])
            self.assertIsNone(notices[0]['stopped'])
            self.assertEqual(self.service('status', self.run_dir, rc=3)['state'], 'blocked')

        self.assertEqual(self.client(rc=3, waiting=withdraw)['error'], 'withdrawn')
        self.assertFalse((self.slot / ledger.BURN).exists())
        self.prepare(self.base / 'second')
        self.enroll()
        done = self.simulate()
        self.service('withdraw', self.run_dir)
        after = self.service('status', self.run_dir, rc=3)
        self.assertEqual((after['state'], after['effect']), ('withheld', 'completed'))
        self.assertEqual(after['receipt_sha256'], done['receipt_sha256'])
        self.assertNotIn('report', after)
        self.assertEqual(self.service('reconcile', self.run_dir, rc=3), after)

    def test_bad_sector_owner_and_unavailable_seals_block_before_consent(self):
        self.image.chmod(0o600)
        self.assertIn('error', self.service('enroll', self.run_dir, rc=3))
        self.assertFalse(self.slot.exists())
        self.image.chmod(0o400)
        self.enroll()
        with patch.object(ledger.pilot_host, 'unprivileged', return_value=False):
            with self.assertRaisesRegex(Denied, 'unprivileged_required'):
                self.simulate()
        with patch.object(os, 'memfd_create', side_effect=PermissionError):
            with self.operator() as book, self.assertRaises(PermissionError):
                supervisor.run(book, mock.FixtureOS(), mock.pins())
            self.assertFalse((self.slot / ledger.BURN).exists())
        original = self.run_dir / 'old.raw'
        self.image.rename(original)
        self.image.write_bytes(original.read_bytes())
        self.image.chmod(0o400)
        with self.assertRaisesRegex(Denied, 'authority_changed'):
            self.simulate()
        self.assertFalse((self.slot / ledger.BURN).exists())

    def test_pinned_actor_and_work_envelope_reject_amendments(self):
        self.enroll()
        saved = (self.slot / ledger.OWNER).read_bytes()
        for key, replacement in (('scope', 'operator'), ('operator', dict(uid=0, gid=0)),
                                 ('task', 'task_' + '0' * 32), ('epoch', 2), ('fence', True),
                                 ('generation', 2), ('subject', 'cus_' + '1' * 32),
                                 ('digest', 'sha256-v1:' + '1' * 64), ('target', 'vm-01'),
                                 ('command', 'never-reveal'), ('expires_at', 2**48),
                                 ('service_sha256', '0' * 64), ('loader_sha256', '1' * 64)):
            with self.subTest(field=key):
                self.change(ledger.OWNER, lambda v: v.update({key: replacement}))
                with self.assertRaises(Denied):
                    self.simulate()
                self.replace(self.slot / ledger.OWNER, saved)
        self.assertFalse((self.slot / ledger.BURN).exists())

    def test_no_reservation_migration_or_user_selected_receipt(self):
        self.enroll()
        other = self.base / 'copy'
        shutil.copytree(self.run_dir, other)
        self.assertEqual(self.service('status', other, rc=3)['error'], 'wrong_service')
        shortcut = self.base / 'link'
        shortcut.symlink_to(self.run_dir)
        self.assertIn('error', self.service('status', shortcut, rc=3))
        extra = self.slot / 'opaque'
        extra.write_bytes(b'never-reveal')
        with self.assertRaisesRegex(Denied, 'foreign_residue'):
            self.simulate()
        extra.unlink()
        self.simulate()
        hard = self.base / 'alias'
        hard.hardlink_to(self.slot / ledger.JOURNAL)
        self.assertNotIn('report', self.service('status', self.run_dir, rc=3))
        hard.unlink()
        (self.slot / ledger.JOURNAL).unlink()
        self.assertIn('error', self.service('enroll', self.run_dir, rc=3))
        self.assertIn('error', self.service('reconcile', self.run_dir, rc=3))

    def test_no_result_on_forged_cleanup_wrong_assignment_or_malformed_record(self):
        self.enroll()
        self.simulate()
        for name, mutate in ((ledger.RESULT, lambda v: v.update(output_sha256='0' * 64)),
                             (ledger.RESULT, lambda v: v.update(exit_code=0)),
                             (ledger.RESULT, lambda v: v.update(eof=False)),
                             (ledger.STOP, lambda v: v['resources'].update(job_discarded=False)),
                             (ledger.STOP, lambda v: v.update(binding='f' * 64)),
                             (ledger.BURN, lambda v: v.update(binding='b' * 64))):
            with self.subTest(name=name):
                path = self.slot / name
                old = path.read_bytes()
                self.change(name, mutate)
                self.assertNotIn('report', self.service('status', self.run_dir, rc=3))
                self.replace(path, old)
        for raw in (b'never-reveal', b'{}\n', b'{"x":1,"x":2}', bytes(8193)):
            self.replace(self.slot / ledger.RESULT, raw)
            self.assertNotIn('report', self.service('status', self.run_dir, rc=3))
