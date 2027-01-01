"""Только модель QEMU в локальном PTY. Никакого устройства или образа владельца."""

from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
import json
import os
import pty
import subprocess
import sys
import threading
from unittest.mock import patch

from pilot_helpers import CLI, PILOT, PilotTest, build_image
import pilot_loader as loader
from pilot_spec import Denied, canonical, sha


class LoaderTest(PilotTest):
    def setUp(self):
        super().setUp()
        self.run_dir.mkdir(mode=0o700)
        self.image = self.run_dir / 'base.raw'
        self.image.write_bytes(build_image())
        self.image.chmod(0o400)
        self.attempt = self.run_dir / 'attempt'
        self.record = self.attempt / 'trial.json'

    @contextmanager
    def confirmed(self):
        mask = os.umask(0o077)
        try:
            with patch.object(loader, 'terminal'), patch.object(loader, 'simulate_card', return_value=True):
                yield
        finally:
            os.umask(mask)

    def test_explicit_simulation_one_receipt_and_no_implicit_second_delivery(self):
        waiting = []

        def concurrent():
            snapshot = self.call('loader-status', self.run_dir, rc=3)
            self.assertEqual((snapshot['state'], snapshot['effect']), ('waiting', 'not_started'))
            waiting.append(snapshot['trial'])
            master, slave = pty.openpty()
            try:
                second = subprocess.run([*CLI, 'loader-test', self.run_dir], stderr=slave, stdin=slave, env={},
                                        stdout=subprocess.PIPE, timeout=5)
                self.assertEqual(second.returncode, 3)
                self.assertEqual(self.reply(second.stdout)['error'], 'state_exists')
            finally:
                os.close(master)
                os.close(slave)

        result = self.terminal('SIMULATE', during=concurrent, loader=True)
        self.assertEqual(result['scope'], 'atrice.loader.simulation/1')
        self.assertEqual(waiting, [result['trial']])
        self.assertEqual((result['state'], result['effect']), ('verified', 'completed'))
        self.assertFalse(result['retry'])
        proof = result['proof']
        self.assertTrue(all(proof[key] is True for key in ('armed', 'delivery_attempted', 'stopped',
                                                          'media_checked', 'cleaned')))
        self.assertLess(proof['elapsed_us'], 5_000_000)
        self.assertLessEqual(0, proof['stop_us'])
        self.assertLessEqual(proof['stop_us'], proof['elapsed_us'])
        self.assertEqual(result['report']['failed_before'], [503])
        self.assertEqual(result['report']['passed_after'], 6)
        self.assertEqual(result['report'], self.call('compare', data=(PILOT / 'candidate.json').read_bytes())['report'])
        self.assertEqual(list(self.attempt.iterdir()), [self.record])
        self.assertEqual(self.record.stat().st_mode & 0o777, 0o600)
        self.assertNotIn(b'proposal', self.record.read_bytes())
        self.assertEqual(self.image.read_bytes(), build_image())
        stamp = self.record.stat().st_mtime_ns
        self.assertEqual(self.call('loader-status', self.run_dir), result)
        self.assertEqual(stamp, self.record.stat().st_mtime_ns)
        self.assertIn('error', self.call('recover', self.attempt, rc=3))
        with self.confirmed(), patch.object(loader.bridge, 'spawn') as spawn:
            with self.assertRaises(FileExistsError):
                loader.local('loader-test', self.run_dir)
            spawn.assert_not_called()

    def test_rejection_and_non_interchangeable_review(self):
        self.assertEqual(self.terminal('REJECT', rc=3, loader=True)['state'], 'rejected')
        self.assertEqual(self.call('loader-status', self.run_dir, rc=3)['effect'], 'not_started')
        self.run_dir = self.base / 'new'
        self.run_dir.mkdir(mode=0o700)
        image = self.run_dir / 'base.raw'
        image.write_bytes(build_image())
        image.chmod(0o400)
        self.assertEqual(self.terminal('REHEARSE', rc=3, loader=True)['error'], 'no_decision')
        self.assertEqual(self.call('loader-status', self.run_dir, rc=3)['state'], 'waiting')

    def test_no_pipeline_or_command_surface(self):
        reply = self.call('loader-test', self.run_dir, data=b'SIMULATE 12345678\n', rc=3)
        self.assertEqual(reply['error'], 'tty_required')
        for args in (('loader-test', '--yes'), ('loader-run',), ('loader-check', '--execute'),
                     ('loader-withdraw',), ('loader-plan', '--image'), ('loader-test', self.run_dir, '--vm'),
                     ('loader-test', self.run_dir, '-netdev', 'user'), ('loader-launch', 'never-reveal')):
            self.assertEqual(self.call(*args, rc=2)['error'], 'usage')
        self.assertFalse(self.attempt.exists())

    def test_bad_image_noexec_or_privileged_user_prevents_card_and_reservation(self):
        for condition in (patch.object(loader.pilot_host, 'unprivileged', return_value=False),
                          patch.object(os, 'memfd_create', side_effect=PermissionError)):
            with condition, patch.object(loader, 'terminal'), patch.object(loader, 'simulate_card') as card:
                with self.assertRaises((Denied, PermissionError)):
                    loader.local('loader-test', self.run_dir)
                card.assert_not_called()
                self.assertFalse(self.attempt.exists())
        self.image.chmod(0o600)
        self.image.write_bytes(bytes(512))
        self.image.chmod(0o400)
        with patch.object(loader, 'terminal'), patch.object(loader, 'simulate_card') as card:
            with self.assertRaisesRegex(Denied, 'wrong_image'):
                loader.local('loader-test', self.run_dir)
            card.assert_not_called()
        self.assertFalse(self.attempt.exists())

    def test_declared_image_replacement_of_even_the_same_bytes_invalidates_consent(self):
        def replace():
            self.image.unlink()
            self.image.write_bytes(build_image())
            self.image.chmod(0o400)

        result = self.terminal('SIMULATE', rc=3, during=replace, loader=True)
        self.assertEqual(result['error'], 'binding_changed')
        self.assertEqual(self.call('loader-status', self.run_dir, rc=3)['state'], 'waiting')

    def test_withdrawal_is_durable_and_distinct_from_stopping(self):
        def withdraw():
            ack = self.call('loader-withdraw', self.run_dir)
            self.assertIsNone(ack['stopped'])
            self.assertEqual(self.call('loader-withdraw', self.run_dir), ack)

        result = self.terminal('SIMULATE', rc=3, during=withdraw, loader=True)
        self.assertEqual(result['error'], 'withdrawn')
        self.assertEqual(self.call('loader-status', self.run_dir, rc=3)['effect'], 'not_started')

    def test_late_withdrawal_closes_report_preserves_effect(self):
        result = self.terminal('SIMULATE', loader=True)
        ack = self.call('loader-withdraw', self.run_dir)
        self.assertEqual(ack['trial'], result['trial'])
        self.assertIsNone(ack['stopped'])
        status = self.call('loader-status', self.run_dir, rc=3)
        self.assertEqual(status['effect'], 'completed')
        self.assertEqual(status['state'], 'withheld')
        self.assertEqual(status['receipt_sha256'], result['receipt_sha256'])
        self.assertNotIn('report', status)

    def test_deadlines_clock_rollback_and_revision_at_collection(self):
        with self.confirmed():
            loader.local('loader-test', self.run_dir)
        data = json.loads(self.record.read_bytes())
        issued, born = data['card']['issued_at'], data['card']['boot_ns']
        for stamp in ((issued - 1, born), (issued + 120, born), (issued, born - 1), (issued, born + 120 * 10**9)):
            with patch.object(loader, 'stamp', return_value=stamp):
                self.assertEqual(loader.local('loader-status', self.run_dir)['state'], 'withheld')
        spec = loader.manifest()
        with patch.object(loader, 'manifest', return_value=dict(spec, loader_sha256='0'*64)):
            self.assertEqual(loader.local('loader-status', self.run_dir)['state'], 'withheld')
        with patch.object(loader.pilot_host, 'boot', return_value='0'*64):
            self.assertNotIn('report', loader.local('loader-status', self.run_dir))
        self.image.chmod(0o600)
        self.assertNotIn('report', self.call('loader-status', self.run_dir, rc=3))

    def test_approval_must_still_be_current_at_receipt_barrier(self):
        stamp = loader.stamp()
        late = (stamp[0] + 60, stamp[1])
        with self.confirmed(), patch.object(loader, 'stamp', side_effect=[stamp, late]), \
                patch.object(loader.bridge, 'spawn') as spawn:
            with self.assertRaisesRegex(Denied, 'expired'):
                loader.local('loader-test', self.run_dir)
            spawn.assert_not_called()

    def test_failed_containment_or_missing_stop_no_proposal(self):
        with self.confirmed(), patch.object(loader.bridge, 'group_empty', return_value=False):
            with self.assertRaisesRegex(Denied, 'stop_unknown'):
                loader.local('loader-test', self.run_dir)
        status = self.call('loader-status', self.run_dir, rc=3)
        self.assertEqual(status['state'], 'unknown')
        self.assertTrue(status['proof']['delivery_attempted'])
        self.assertIsNone(status['proof']['stopped'])
        self.assertFalse(status['proof']['cleaned'])
        self.assertNotIn('report', status)

    def test_loss_after_execution_before_receipt_no_replay(self):
        real = loader.persist

        def fail(fd, data):
            if data['state'] == 'verified':
                raise OSError('no durable result')
            real(fd, data)

        with self.confirmed(), patch.object(loader, 'persist', side_effect=fail):
            with self.assertRaisesRegex(OSError, 'no durable result'):
                loader.local('loader-test', self.run_dir)
        first = self.call('loader-status', self.run_dir, rc=3)
        self.assertEqual((first['state'], first['effect'], first['retry']), ('unknown', 'unknown', False))
        self.assertNotIn('report', first)
        self.assertEqual(first, self.call('loader-status', self.run_dir, rc=3))
        with self.confirmed(), patch.object(loader.bridge, 'spawn') as spawn:
            with self.assertRaises(FileExistsError):
                loader.local('loader-test', self.run_dir)
            spawn.assert_not_called()

    def test_abrupt_exit_after_intent_then_restart(self):
        script = """
import os,sys
sys.path.insert(0, sys.argv[1])
import pilot_loader as loader
os.umask(0o077)
loader.terminal=lambda:None
loader.simulate_card=lambda _:True
loader.bridge.simulate=lambda *args:os._exit(89)
loader.local('loader-test', sys.argv[2])
"""
        result = subprocess.run([sys.executable, '-I', '-B', '-S', '-c', script, PILOT, self.run_dir],
                                env={}, capture_output=True, timeout=8)
        self.assertEqual((result.returncode, result.stdout, result.stderr), (89, b'', b''))
        status = self.call('loader-status', self.run_dir, rc=3)
        self.assertEqual(status['state'], 'unknown')
        self.assertIsNone(status['proof']['stopped'])
        self.assertFalse(status['retry'])

    def test_controller_death_while_armed_kills_the_single_child(self):
        # Отдельный процесс собирает осиротевшего подставного получателя по SIGCHLD.
        script = """
import os,sys,ctypes,signal
sys.path.insert(0, sys.argv[1])
import pilot_loader as loader
os.umask(0o077)
assert ctypes.CDLL(None).prctl(36, 1, 0, 0, 0) == 0
# Оставляем вход открытым у сборщика, чтобы EOF не мог подменить смерть по сигналу.
reader,writer = os.pipe()
parent = os.fork()
if parent == 0:
    loader.terminal=lambda:None
    loader.simulate_card=lambda _:True
    start = loader.bridge.subprocess.Popen
    def still_open(args, **opts):
        opts['stdin'] = reader
        return start(args, **opts)
    loader.bridge.subprocess.Popen = still_open
    check = loader.bridge.restrictions
    def crash(pid):
        check(pid)
        os._exit(91)
    loader.bridge.restrictions = crash
    loader.local('loader-test', sys.argv[2])
    os._exit(92)
assert os.waitstatus_to_exitcode(os.waitpid(parent,0)[1]) == 91
assert os.waitstatus_to_exitcode(os.waitpid(-1,0)[1]) == -signal.SIGKILL
os.close(reader)
os.close(writer)
try:
    os.waitpid(-1, os.WNOHANG)
except ChildProcessError:
    sys.exit(0)
sys.exit(93)
"""
        result = subprocess.run([sys.executable, '-I', '-B', '-S', '-c', script, PILOT, self.run_dir],
                                env={}, capture_output=True, timeout=10)
        self.assertEqual((result.returncode, result.stdout, result.stderr), (0, b'', b''))
        status = self.call('loader-status', self.run_dir, rc=3)
        self.assertEqual(status['state'], 'unknown')
        self.assertIsNone(status['proof']['stopped'])
        self.assertFalse(status['retry'])
        self.assertNotIn('report', status)

    def test_revision_change_after_approval_prevents_process_creation(self):
        before = loader.manifest()
        after = dict(before, loader_sha256='1'*64)
        with self.confirmed(), patch.object(loader, 'manifest', side_effect=[before, before, after]), \
                patch.object(loader.bridge, 'spawn') as spawn:
            with self.assertRaisesRegex(Denied, 'binding_changed'):
                loader.local('loader-test', self.run_dir)
            spawn.assert_not_called()
        self.assertEqual(self.call('loader-status', self.run_dir, rc=3)['state'], 'unknown')

    def test_revoked_while_armed_no_byte_of_project_delivered(self):
        restrict = loader.bridge.restrictions

        def revoke(pid):
            restrict(pid)
            self.call('loader-withdraw', self.run_dir)

        with self.confirmed(), patch.object(loader.bridge, 'restrictions', side_effect=revoke), \
                patch.object(loader.bridge, 'deliver') as deliver:
            with self.assertRaisesRegex(Denied, 'withdrawn'):
                loader.local('loader-test', self.run_dir)
            deliver.assert_not_called()
        status = self.call('loader-status', self.run_dir, rc=3)
        self.assertTrue(status['proof']['stopped'] and status['proof']['cleaned'])
        self.assertFalse(status['proof']['delivery_attempted'])
        self.assertNotIn('report', status)

    def test_concurrent_withdrawal_cannot_ack_in_the_middle_of_delivery(self):
        bridge = loader.bridge
        flock, deliver, finish = bridge.fcntl.flock, bridge.deliver, bridge.finish
        contention = threading.Event()
        pending = []

        def observe_conflict(*args):
            try:
                return flock(*args)
            except BlockingIOError:
                contention.set()
                raise

        def overlap(fds, binding):
            pending.append(pool.submit(loader.local, 'loader-withdraw', self.run_dir))
            self.assertTrue(contention.wait(timeout=2))
            self.assertFalse(pending[0].done())
            self.assertFalse((self.attempt / 'withdrawn').exists())
            deliver(fds, binding)

        def confirm_exit(proc, proof):
            finish(proc, proof)
            self.assertEqual(pending[0].result(timeout=2)['state'], 'withdraw_requested')

        with ThreadPoolExecutor(1) as pool, self.confirmed(), \
                patch.object(bridge.fcntl, 'flock', side_effect=observe_conflict), \
                patch.object(bridge, 'deliver', side_effect=overlap), \
                patch.object(bridge, 'finish', side_effect=confirm_exit):
            with self.assertRaisesRegex(Denied, 'withdrawn'):
                loader.local('loader-test', self.run_dir)
        status = self.call('loader-status', self.run_dir, rc=3)
        self.assertTrue(status['proof']['delivery_attempted'])
        self.assertTrue(status['proof']['stopped'])
        self.assertNotIn('report', status)

    def test_malformed_receipts_or_residue_never_release_report(self):
        self.terminal('SIMULATE', loader=True)
        raw = self.record.read_bytes()
        for path, field, value in (('card', 'generation', 2), ('card', 'fence', 2), ('card', 'publish', True),
                                  ('card', 'scope', 'never-reveal'), ('card', 'trial', 'never-reveal'),
                                  ('proof', 'stopped', None), ('proof', 'armed', 1), ('proof', 'cleaned', False),
                                  ('proof', 'stop_us', True), ('proof', 'stop_us', 15_000_000),
                                  ('proof', 'elapsed_us', 5_000_000), ('proof', 'elapsed_us', -1),
                                  (None, 'report_sha256', 'never-reveal'), (None, 'binding', '0' * 64)):
            data = json.loads(raw)
            del data['receipt_sha256']
            (data[path] if path else data)[field] = value
            self.record.write_bytes(canonical(dict(data, receipt_sha256=sha(canonical(data)))))
            self.assertNotIn('report', self.call('loader-status', self.run_dir, rc=3))
        self.record.write_bytes(raw)
        (self.attempt / 'unexpected').touch()
        self.assertEqual(self.call('loader-status', self.run_dir, rc=3)['state'], 'withheld')
