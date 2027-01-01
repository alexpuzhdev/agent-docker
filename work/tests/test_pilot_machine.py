"""Образ, реальная граница execve подставного процесса и физические ограничения memfd."""

import fcntl
import json
import os
from pathlib import Path
import select
import subprocess
import sys
import time
from types import SimpleNamespace
from unittest.mock import Mock, patch

from pilot_helpers import PILOT, PilotTest, build_image
import pilot_bridge as bridge
import pilot_machine as machine
from pilot_spec import Denied, canonical, original, sha


CAPTURE = json.loads(Path(__file__).with_name('pilot_argv.json').read_bytes())
TAG = bytes(range(32))


def staged():
    return machine.media(machine.MOCK_ROM, build_image(), TAG)


class MachineTest(PilotTest):
    def test_rebuild_boot_sector_and_check_fixed_inputs_without_booting(self):
        image = build_image()
        build_image.cache_clear()
        self.assertEqual(image, build_image())
        self.assertEqual((len(image), image[-2:]), (512, b'\x55\xaa'))
        self.assertEqual(sha(image), machine.IMAGE)
        source = original()
        self.assertIn(b'A27IN01\nA27OUT1\n' + source['checks.json'] + source['retry.json'] +
                      b'{"retry":[429,503]}\n', image)
        spec = self.call('loader-plan')
        self.assertEqual(spec['recipe']['image_sha256'], sha(image))
        self.assertEqual(spec['recipe']['plan_sha256'], self.call('plan')['plan_sha256'])
        self.assertEqual(spec['loader_sha256'], sha(canonical(spec['recipe'])))
        self.assertEqual(spec['recipe']['argv'], CAPTURE)
        self.assertIs(spec['recipe']['launch'], False)
        self.assertEqual(self.call('loader-plan'), spec)

    def test_fixed_vector_does_not_admit_more_options(self):
        self.assertEqual(CAPTURE[0], '/usr/bin/qemu-system-x86_64')
        self.assertEqual(CAPTURE.count('-drive'), 2)
        for option in ('-nic', '-monitor', '-serial', '-parallel', '-display'):
            self.assertEqual(CAPTURE[CAPTURE.index(option)+1], 'none')
        self.assertIn('accel=kvm', CAPTURE[CAPTURE.index('-machine')+1])
        self.assertEqual(CAPTURE[CAPTURE.index('-smp')+1], '1')
        self.assertEqual(CAPTURE[CAPTURE.index('-m')+1], '512M')
        for denied in ('tcg', '-netdev', 'user,id=', 'hostfwd', 'guestfwd', '-fsdev', '-virtfs',
                       '-qmp', '-incoming', '-snapshot', '-daemonize', 'socket,', 'shell', 'qcow'):
            self.assertNotIn(denied, ' '.join(CAPTURE))
        for args in ((3, 3, 4), (2, 3, 4), (3, 4, True), ('3', 4, 5), (3, 4, '5,readonly=off')):
            with self.assertRaises(Denied):
                machine.command(*args)

    def test_argv_seen_in_proc_and_child_handshake_match_capture_before_delivery(self):
        with staged() as fds:
            proc = bridge.spawn(fds)
            try:
                self.assertTrue(select.select([proc.stdout], [], [], 4)[0])
                cmdline = Path(f'/proc/{proc.pid}/cmdline').read_bytes().rstrip(b'\0').decode().split('\0')
                expected = [arg.format(rom=fds[0], base=fds[1], job=fds[2]) for arg in CAPTURE]
                self.assertEqual(cmdline[:5], [sys.executable, '-I', '-B', '-S', str(PILOT / 'fake_qemu.py')])
                self.assertEqual(cmdline[5:], expected)
                self.assertEqual(Path(f'/proc/{proc.pid}/environ').read_bytes(), b'')
                self.assertEqual(proc.stdout.read(36), b'ARM1' + bytes.fromhex(sha(canonical(expected))))
                bridge.restrictions(proc.pid)
                self.assertEqual(os.pread(fds[2], 512, 0), bytes(512))
                machine.deliver(fds, TAG)
                proc.stdin.write(b'\x01')
                self.assertEqual(proc.wait(timeout=3), machine.EXIT_OK)
                report = machine.response(TAG, proc.stdout.read(513))
                self.assertEqual(report['passed_after'], 6)
            finally:
                bridge.finish(proc, bridge.evidence())
        self.assertTrue(all(bridge.closed(fd) for fd in fds))

    def test_altered_argv_rejected_before_delivery(self):
        with staged() as fds:
            original_command = machine.command(*fds)
            with patch.object(bridge, 'command', return_value=original_command + ['-nic', 'user']):
                proc = bridge.spawn(fds)
            try:
                self.assertEqual(proc.wait(timeout=4), 70)
                self.assertEqual(proc.stdout.read(1), b'')
                self.assertEqual(os.pread(fds[2], 1, 0), b'\0')
            finally:
                bridge.finish(proc, bridge.evidence())
            machine.deliver(fds, TAG)

    def test_noexec_immutable_rom_boot_and_capped_disk(self):
        with staged() as fds:
            for fd in fds:
                with self.assertRaises(PermissionError):
                    os.fchmod(fd, 0o700)
                with self.assertRaises(PermissionError):
                    os.ftruncate(fd, 0)
            for fd in fds[:2]:
                with self.assertRaises(PermissionError):
                    os.pwrite(fd, b'x', 0)
            disk = fds[2]
            self.assertEqual(os.fstat(disk).st_size, 16 * 1024**2)
            with self.assertRaises(PermissionError):
                os.pwrite(disk, b'x', machine.DISK)
            self.assertEqual(os.pread(disk, 1, machine.DISK), b'')
            machine.deliver(fds, TAG)
            self.assertEqual(os.pread(disk, 512, 0), machine.request(TAG))
            with self.assertRaisesRegex(Denied, 'occupied_medium'):
                machine.deliver(fds, TAG)

    def test_touched_disk_or_substituted_image_and_missing_seal_block_output(self):
        with self.assertRaisesRegex(Denied, 'unexpected_disk_data'), staged() as fds:
            machine.deliver(fds, TAG)
            os.pwrite(fds[2], b'x', machine.DISK - 1)
        self.assertTrue(all(bridge.closed(fd) for fd in fds))
        with self.assertRaisesRegex(Denied, 'wrong_image'), machine.media(machine.MOCK_ROM, bytes(512), TAG):
            self.fail('image mismatch')
        with patch.object(fcntl, 'fcntl', return_value=0), self.assertRaisesRegex(Denied, 'missing_noexec'), staged():
            self.fail('no seal')

    def test_stale_frame_duplicate_trailing_byte_and_modified_test_refused(self):
        frame = b'A27OUT1\n' + TAG + original()['checks.json'] + b'{"retry":[429,503]}\n'
        self.assertEqual(machine.response(TAG, frame)['failed_before'], [503])
        for malformed in (frame + frame, b'not-a-frame', frame[:-1], frame + b'\0', frame.replace(b'400', b'401'),
                          frame.replace(b'429,503', b'429,500'), frame.replace(TAG, TAG[::-1])):
            with self.assertRaises(Denied):
                machine.response(TAG, malformed)


class StopTest(PilotTest):
    def setUp(self):
        super().setUp()
        self.journal = os.open(self.base, os.O_RDONLY | os.O_DIRECTORY)
        self.addCleanup(os.close, self.journal)

    def test_bad_handshake_overflow_wrong_exit_and_eof_are_quarantined(self):
        tag = b'ARM1' + bytes.fromhex(sha(canonical(machine.command(3, 4, 5))))
        for frame, code, reason in ((b'', 33, 'no_handshake'), (bytes(36), 33, 'wrong_argv'),
                                    (tag + bytes(513), 33, 'oversized_frame'),
                                    (tag + b'synthetic', 0, 'abnormal_exit')):
            reader, writer = os.pipe()
            with os.fdopen(reader, 'rb') as source, open(os.devnull, 'wb') as sink:
                os.write(writer, frame)
                os.close(writer)
                proc = SimpleNamespace(pid=0, stdout=source, stdin=sink, poll=lambda: code, returncode=code)
                with patch.object(bridge, 'restrictions'), patch.object(bridge, 'deliver'), \
                        self.assertRaisesRegex(Denied, reason):
                    bridge.exchange(proc, (3, 4, 5), TAG, lambda: None, bridge.clock()+2,
                                    bridge.evidence(), self.journal)

    def test_late_wait_does_not_set_stopped(self):
        proc = SimpleNamespace(pid=0, stdin=Mock(), stdout=Mock(),
                               poll=lambda: 33, wait=lambda timeout: None)
        proof = bridge.evidence()
        with patch.object(bridge, 'group_empty', return_value=True), \
                patch.object(bridge, 'clock', side_effect=[0, bridge.STOP_S]):
            bridge.finish(proc, proof)
        self.assertIsNone(proof['stopped'])
        self.assertIsNone(proof['stop_us'])
        proc.stdin.close.assert_called_once_with()
        proc.stdout.close.assert_called_once_with()

    def test_hanging_child_killed_and_reaped_within_budget(self):
        proof = bridge.evidence()
        children = []

        def blocked(fds):
            # Пустой канал вместо зависшего исполнителя. Внешних команд и ВМ нет.
            child = subprocess.Popen([sys.executable, '-I', '-B', '-S', '-c', 'import os;os.read(0,1)'],
                                     stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                     stderr=subprocess.DEVNULL, start_new_session=True, env={})
            children.append(child)
            return child

        start = time.monotonic()
        with patch.object(bridge, 'spawn', side_effect=blocked), patch.object(bridge, 'MOCK_S', 1), \
                self.assertRaisesRegex(Denied, 'delivery_timeout'):
            bridge.simulate(build_image(), TAG, lambda: None, proof, self.journal)
        self.assertLess(time.monotonic() - start, bridge.STOP_S)
        self.assertEqual(len(children), 1)
        self.assertLess(children[0].returncode, 0)
        with self.assertRaises(ChildProcessError):
            os.waitpid(children[0].pid, os.WNOHANG)
        self.assertTrue(proof['stopped'] and proof['cleaned'])
        self.assertFalse(proof['delivery_attempted'])

    def test_no_success_without_independent_group_or_cleanup_observation(self):
        for check, reason in (('group_empty', 'stop_unknown'), ('closed', 'cleanup_unknown')):
            proof = bridge.evidence()
            with patch.object(bridge, check, return_value=False), self.assertRaisesRegex(Denied, reason):
                bridge.simulate(build_image(), TAG, lambda: None, proof, self.journal)
            self.assertFalse(proof['cleaned'])

    def test_revocation_at_handshake_and_after_delivery(self):
        for after in (False, True):
            proof = bridge.evidence()

            def guard():
                if proof['armed'] and proof['delivery_attempted'] == after:
                    raise Denied('withdrawn')

            with self.assertRaisesRegex(Denied, 'withdrawn'):
                bridge.simulate(build_image(), TAG, guard, proof, self.journal)
            self.assertIs(proof['delivery_attempted'], after)
            self.assertTrue(proof['stopped'] and proof['cleaned'])

    def test_wrong_process_limits_abort_before_delivery(self):
        proof = bridge.evidence()
        with patch.object(bridge.resource, 'prlimit', return_value=(-1, -1)), \
                self.assertRaisesRegex(Denied, 'unsafe_limits'):
            bridge.simulate(build_image(), TAG, lambda: None, proof, self.journal)
        self.assertTrue(proof['stopped'] and proof['cleaned'])
        self.assertFalse(proof['delivery_attempted'])
