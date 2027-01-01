"""Сбой и восстановление службы в отдельных процессах и с контролируемыми барьерами."""

from concurrent.futures import ThreadPoolExecutor
import subprocess
import sys
import threading
from unittest.mock import patch

from service_helpers import SERVICE, ServiceCase, ledger, mock, supervisor
import a27_policy as policy
import pilot_bridge as bridge
from pilot_spec import Denied


class ServiceRecoveryTest(ServiceCase):
    def setUp(self):
        super().setUp()
        self.enroll()

    def unresolved(self, stopped=None):
        answer = self.service('reconcile', self.run_dir, rc=3)
        self.assertEqual((answer['state'], answer['effect'], answer['retry']), ('unknown', 'unknown', False))
        self.assertIs(answer['stopped'], stopped)
        self.assertIs(answer['cleaned'], stopped)
        self.assertNotIn('report', answer)
        self.assertEqual(answer, self.service('status', self.run_dir, rc=3))
        with self.assertRaisesRegex(Denied, 'assignment_consumed'), patch.object(bridge, 'spawn') as spawn:
            self.simulate()
        spawn.assert_not_called()

    def crash(self, point):
        # Завершаем только своего дочернего Python на точно заданном переходе. Ни одного PID из журнала.
        program = """
import os, sys
from pathlib import Path
svc=Path(sys.argv[1])
sys.path[:0]=list(map(str,(svc,svc.parent,svc.parent.parent)))
import a27_supervisor as s, a27_ledger as l, a27_mock as m
s.terminal=lambda:None
s.decide=lambda *args:True
point=sys.argv[3]
if point=='armed':
    import ctypes, signal, pilot_bridge as bridge
    # Наблюдатель теста подбирает осиротевшего получателя. Открытый канал исключает выход по EOF.
    assert ctypes.CDLL(None).prctl(36,1,0,0,0)==0
    rd,wr=os.pipe()
    controller=os.fork()
    if controller:
        assert os.waitstatus_to_exitcode(os.waitpid(controller,0)[1])==77
        assert os.waitstatus_to_exitcode(os.waitpid(-1,0)[1])==-signal.SIGKILL
        os.close(rd)
        os.close(wr)
        sys.exit(77)
    spawn=bridge.subprocess.Popen
    restrictions=bridge.restrictions
    def pipe(args,**options):
        options['stdin']=rd
        return spawn(args,**options)
    def die(pid):
        restrictions(pid)
        os._exit(77)
    bridge.subprocess.Popen=pipe
    bridge.restrictions=die
save=l.Ledger.save
def barrier(self,state,*args):
    if point=='burn' and state=='unknown': os._exit(77)
    if point=='proof' and state=='verified': os._exit(77)
    result=save(self,state,*args)
    if point==state: os._exit(77)
    return result
l.Ledger.save=barrier
with l.storage(sys.argv[2]) as book:
    s.run(book,m.FixtureOS(),m.pins())
"""
        proc = subprocess.run([sys.executable, '-I', '-B', '-S', '-c', program, SERVICE, self.run_dir, point],
                              env={}, capture_output=True, timeout=12)
        self.assertEqual((proc.returncode, proc.stdout, proc.stderr), (77, b'', b''))

    def test_controller_vanishes_when_waiting(self):
        self.crash('waiting')
        answer = self.service('reconcile', self.run_dir, rc=3)
        self.assertEqual((answer['state'], answer['effect']), ('abandoned', 'not_started'))
        self.assertFalse((self.slot / ledger.BURN).exists())
        with self.assertRaisesRegex(Denied, 'assignment_consumed'):
            self.simulate()

    def test_controller_vanishes_between_reservation_and_intent(self):
        self.crash('burn')
        self.unresolved()

    def test_controller_vanishes_after_intent(self):
        self.crash('unknown')
        self.unresolved()

    def test_live_worker_dies_with_controller_but_observer_has_not_committed(self):
        self.crash('armed')
        self.assertTrue((self.slot / ledger.ARMED).exists())
        self.assertFalse((self.slot / ledger.STOP).exists())
        self.unresolved()

    def test_controller_vanishes_after_cleanup_before_final_receipt(self):
        self.crash('proof')
        self.assertIsNone(self.service('status', self.run_dir, rc=3)['stopped'])
        self.unresolved(stopped=True)

    def test_lost_client_response_after_commit_returns_identical_receipt(self):
        self.crash('verified')
        recovered = self.service('reconcile', self.run_dir)
        self.assertEqual(recovered['report']['passed_after'], 6)
        self.assertEqual(recovered, self.service('status', self.run_dir))
        with self.assertRaisesRegex(Denied, 'assignment_consumed'):
            self.simulate()

    def test_old_observer_cannot_close_assignment_in_different_boot(self):
        self.crash('proof')
        with self.operator() as book, patch.object(supervisor.pilot_host, 'boot', return_value='b'*64):
            with self.assertRaisesRegex(Denied, 'different_boot'):
                supervisor.reconcile(book, mock.pins())
            self.assertIsNone(book.load()['proof'])

    def test_ambiguous_observer_after_controller_loss_does_not_count(self):
        self.crash('proof')
        self.change(ledger.STOP, lambda v: v.update(unit='a' * 64))
        self.assertIn('error', self.service('reconcile', self.run_dir, rc=3))
        self.assertIsNone(self.service('status', self.run_dir, rc=3)['stopped'])
        with self.assertRaisesRegex(Denied, 'assignment_consumed'):
            self.simulate()

    def test_crash_before_second_journal_write_makes_a_tombstone(self):
        real = ledger.persist

        def fail(fd, data):
            if data['state'] == 'unknown':
                raise OSError('synthetic fsync failure')
            real(fd, data)

        with patch.object(ledger, 'persist', side_effect=fail), patch.object(bridge, 'spawn') as spawn:
            with self.assertRaises(OSError):
                self.simulate()
            spawn.assert_not_called()
        self.unresolved()

    def test_no_success_on_missing_stop_or_failed_containment(self):
        with patch.object(bridge, 'group_empty', return_value=False):
            with self.assertRaisesRegex(Denied, 'stop_unconfirmed'):
                self.simulate()
        self.unresolved()
        self.prepare(self.base / 'other')
        self.enroll()
        host = mock.FixtureOS()
        with patch.object(host, 'observe', return_value={}), patch.object(host, 'exchange') as exchange:
            with self.assertRaises(Denied):
                self.simulate(host)
            exchange.assert_not_called()
        self.unresolved()

    def test_revoke_after_arming_prevents_project_and_distinguishes_stop(self):
        check = bridge.restrictions

        def withdraw(pid):
            check(pid)
            self.assertIsNone(self.service('withdraw', self.run_dir)['stopped'])

        with patch.object(bridge, 'restrictions', side_effect=withdraw), patch.object(bridge, 'deliver') as send:
            with self.assertRaisesRegex(Denied, 'withdrawn'):
                self.simulate()
            send.assert_not_called()
        self.unresolved(stopped=True)

    def test_revocation_wins_after_delivery_before_release(self):
        host = mock.FixtureOS()
        issue = host.receipt

        def cancel(stop, report):
            self.service('withdraw', self.run_dir)
            return issue(stop, report)

        with patch.object(host, 'receipt', side_effect=cancel), self.assertRaisesRegex(Denied, 'withdrawn'):
            self.simulate(host)
        self.unresolved(stopped=True)

    def test_revoke_cannot_ack_in_the_middle_of_a_locked_delivery(self):
        original = bridge.deliver
        entered, finished = threading.Event(), threading.Event()

        def withdraw():
            with ledger.storage(self.run_dir) as book:
                entered.set()
                with bridge.ordered(book.fd, withdrawing=True):
                    answer = book.withdraw()
                finished.set()
                return answer

        def deliver(fds, binding):
            futures.append(pool.submit(withdraw))
            self.assertTrue(entered.wait(1))
            self.assertFalse(finished.wait(.025))
            original(fds, binding)

        futures = []
        with ThreadPoolExecutor(1) as pool, patch.object(bridge, 'deliver', side_effect=deliver):
            try:
                self.simulate()
            except Denied:
                pass  # Отзыв может опередить завершение и закрыть выдачу уже в этом процессе.
            self.assertEqual(futures[0].result(timeout=3)['state'], 'withdraw_requested')
        self.assertNotIn('report', self.service('status', self.run_dir, rc=3))

    def test_exclusive_lease_prevents_two_controllers(self):
        with self.operator() as book, ledger.lease(book.root):
            with self.assertRaisesRegex(Denied, 'controller_busy'):
                self.simulate()
            self.assertEqual(book.load()['state'], 'offered')
        self.assertEqual(self.simulate()['state'], 'verified')

    def test_expiration_and_clock_rollback_withhold_completed_result(self):
        result = self.simulate()
        with self.operator() as book:
            data = book.load()
            card = data['card']
            start, tick = card['issued_at'], card['boot_ns']
            for sample in ((start + 120, tick), (start, tick + 120_000_000_000),
                           (start - 1, tick), (start, tick - 1)):
                with patch.object(ledger, 'stamp', return_value=sample):
                    snapshot = supervisor.status(book, mock.pins())
                    self.assertEqual(snapshot['state'], 'withheld')
                    self.assertEqual(snapshot['receipt_sha256'], result['receipt_sha256'])
                    self.assertNotIn('report', snapshot)

    def test_card_has_closed_window_and_grant_must_cover_stop(self):
        with self.operator() as book:
            grant = book.grant
            t, ns = grant['issued_at'], grant['boot_ns']
            card = policy.make_card(grant, {}, t, ns)
            for when, boot in ((t+60, ns), (t, ns+60_000_000_000), (t-1, ns)):
                with self.assertRaisesRegex(Denied, 'expired'):
                    supervisor.decision(grant, card, when, boot)
            for when, boot in ((t+765, ns), (t, ns+765_000_000_000)):
                with self.assertRaisesRegex(Denied, 'short_authority'):
                    policy.live(grant, policy.make_card(grant, {}, when, boot), when, boot)

    def test_too_slow_stop_or_forged_result_stays_unknown(self):
        with patch.object(supervisor, 'clock', side_effect=[11, 26]):
            with self.assertRaisesRegex(Denied, 'stop_timeout'):
                self.simulate()
        self.unresolved(stopped=True)
        self.prepare(self.base / 'next')
        self.enroll()
        with patch.object(mock.FixtureOS, 'receipt', return_value={}), self.assertRaises(Denied):
            self.simulate()
        self.unresolved(stopped=True)

    def test_revision_drift_after_approval_prevents_arming(self):
        host = mock.FixtureOS()
        read = host.inspect
        calls = 0

        def change(grant):
            nonlocal calls
            calls += 1
            if calls == 2:
                self.image.chmod(0o600)
            return read(grant)

        with patch.object(host, 'inspect', side_effect=change), patch.object(host, 'contain') as arm:
            with self.assertRaises(Denied):
                self.simulate(host)
            arm.assert_not_called()
        self.assertFalse((self.slot / ledger.BURN).exists())

    def test_eligible_but_different_process_after_arm_cannot_get_data(self):
        host = mock.FixtureOS()
        observe = host.observe
        switched = False
        original = bridge.restrictions

        def change(pid):
            nonlocal switched
            original(pid)
            switched = True

        def newer():
            current = observe()
            if switched:
                current['namespaces']['net'] += 100
            return current

        with patch.object(host, 'observe', side_effect=newer), patch.object(bridge, 'deliver') as send, \
                patch.object(bridge, 'restrictions', side_effect=change):
            with self.assertRaisesRegex(Denied, 'process_changed'):
                self.simulate(host)
            send.assert_not_called()
        self.unresolved(stopped=True)

    def test_same_profile_substituted_after_completion_is_not_the_same_observation(self):
        self.simulate()
        self.change(ledger.ARMED, lambda v: v['namespaces'].update(pid=3333))
        self.assertEqual(self.service('status', self.run_dir, rc=3)['error'], 'wrong_proof')

    def test_no_second_send_after_corrupted_intent_or_approval(self):
        self.crash('unknown')
        path = self.slot / ledger.JOURNAL
        saved = path.read_bytes()
        with ledger.storage(self.run_dir) as book:
            data = book.load()
            for approval in (dict(data['approval'], verb='REVIEW'),
                             dict(data['approval'], at=data['card']['issued_at'] + 60),
                             dict(data['approval'], card_sha256='0'*64)):
                book.save('unknown', data['card'], approval)
                with self.assertRaises(Denied):
                    supervisor.status(book, mock.pins())
                with self.assertRaisesRegex(Denied, 'assignment_consumed'):
                    self.simulate()
            path.write_bytes(saved)
        self.unresolved()
