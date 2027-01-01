"""Все положительные факты хоста подставные. Вызова реального KVM в тестах нет."""

from contextlib import redirect_stdout
import io
import json
import os
import stat
from types import SimpleNamespace
import time
from unittest.mock import patch

from pilot_helpers import PilotTest, build_image, entry
import pilot_host as host
from pilot_machine import LIMITS, MOCK_ROM, manifest
from pilot_spec import Denied, canonical, plan, sha


class HostGateTest(PilotTest):
    def setUp(self):
        super().setUp()
        self.pool = self.base / 'pool'
        self.pool.mkdir()
        self.scratch = self.pool / 'scratch'
        self.scratch.mkdir(mode=0o700)
        self.image = self.pool / 'base.raw'
        self.image.write_bytes(build_image())
        self.image.chmod(0o440)
        self.rom = self.pool / 'bios.bin'
        self.rom.write_bytes(b'fixture'.ljust(65536, b'0'))
        self.rom.chmod(0o440)
        self.binary = self.base / host.QEMU
        self.binary.write_bytes(b'\x7fELF\x02\x01\x01'.ljust(16, b'\0') +
                                b'\x03\x00\x3e\x00' + bytes(44))  # Только заголовок, без кода.
        self.binary.chmod(0o750)
        self.permit = self.pool / 'permit.json'
        now = int(time.time())
        self.grant = dict(version='atrice.pilot.preflight/2', uid=os.getuid(), gid=os.getgid(),
                          loader_sha256=manifest()['loader_sha256'], bios_sha256=sha(self.rom.read_bytes()),
                          boot_sha256='a' * 64, plan_sha256=plan()['plan_sha256'], nonce='1' * 32,
                          not_before=now - 1, expires_at=now + 600, image_sha256=sha(self.image.read_bytes()),
                          qemu_sha256=sha(self.binary.read_bytes()))
        self.permit.write_bytes(canonical(self.grant))
        self.permit.chmod(0o640)
        self.checks = {k: True for k in host.CHECKS}
        self.owner = host.trusted
        for key, value in (('POOL', self.pool), ('BIN', self.base)):
            self.mock(host, key, new=value)
        self.mock(host, 'trusted')  # Разрешаем тестовые каталоги обычного пользователя вместо root.
        self.mock(host, 'boot', return_value='a' * 64)
        self.mock(host, 'inventory', return_value=self.checks)
        self.api = self.mock(host, 'check_api')
        self.review = self.mock(entry, 'decide', return_value=True)
        self.mock(entry.subprocess, 'run', side_effect=AssertionError('no executable allowed'))

    def mock(self, obj, name, **opts):
        value = patch.object(obj, name, **opts)
        self.addCleanup(value.stop)
        return value.start()

    def probe(self, expected=3, review=False, loader=False):
        output = io.StringIO()
        mask = os.umask(0o077)
        try:
            with redirect_stdout(output):
                code = entry.main(['loader-check' if loader else 'review' if review else 'preflight'])
        finally:
            os.umask(mask)
        self.assertEqual(code, expected, output.getvalue())
        return self.reply(output.getvalue().encode())

    def test_even_complete_candidate_and_terminal_review_cannot_authorize_launch(self):
        result = self.probe(4)
        self.assertEqual(result['host'], 'candidate')
        self.assertIn('reviewed_launcher', result['outstanding'])
        self.assertIn('network_and_disk_enforcement', result['outstanding'])
        self.review.assert_not_called()
        self.assertEqual(self.probe(4, True)['review'], 'reviewed_only')
        self.assertEqual(self.api.call_count, 3)
        self.assertFalse(self.review.call_args.kwargs['rehearsal'])
        self.review.return_value = False
        self.assertEqual(self.probe(review=True)['review'], 'rejected')
        self.assertEqual(self.api.call_count, 4)

    def test_each_missing_or_ambiguous_host_condition_fails_before_device_open(self):
        for name in host.CHECKS:
            with self.subTest(name=name):
                del self.checks[name]
                self.assertIn(name, self.probe(review=True)['failed_checks'])
                for unknown in (None, False, 1, 'yes'):
                    self.checks[name] = unknown
                    self.assertIn(name, self.probe()['failed_checks'])
                self.checks[name] = True
        self.api.assert_not_called()
        self.review.assert_not_called()

    def test_ordinary_user_cannot_self_attest_root_trust(self):
        self.owner(SimpleNamespace(st_uid=0, st_mode=0o750))
        for uid, mode in ((0, 0o777), (0, 0o770), (123, 0o700)):
            with self.assertRaisesRegex(Denied, 'unsafe_owner'):
                self.owner(SimpleNamespace(st_uid=uid, st_mode=mode))

    def test_privileged_identity_and_capabilities_are_not_accepted(self):
        clean = b'CapInh:\t0000\nCapPrm:\t0000\nCapEff:\t0000\nCapAmb:\t0000\n'
        with patch.object(host.os, 'getresuid', return_value=(91, 91, 91)) as uid, \
                patch.object(host.os, 'getresgid', return_value=(80, 80, 80)), \
                patch.object(host.os, 'getgroups', return_value=[80, 81]) as groups, \
                patch.object(host, 'kernel', return_value=clean) as read:
            self.assertTrue(host.unprivileged())
            for value in ((0, 0, 0), (91, 91, 0), (91, 911, 91)):
                uid.return_value = value
                self.assertFalse(host.unprivileged())
            uid.return_value = (91, 91, 91)
            groups.return_value = [0, 80]
            self.assertFalse(host.unprivileged())
            groups.return_value = [80]
            for tag in (b'CapInh', b'CapPrm', b'CapEff', b'CapAmb'):
                read.return_value = clean.replace(tag + b':\t0000', tag + b':\t0001')
                self.assertFalse(host.unprivileged())
            read.return_value = b'CapEff:\t0000\n'
            self.assertFalse(host.unprivileged())

    def test_minimum_memory_and_management_boundary(self):
        with patch.object(host, 'kernel', return_value=b'MemAvailable: 1048576 kB\n') as read:
            self.assertTrue(host.memory())
            read.return_value = b'MemAvailable: 1048575 kB\n'
            self.assertFalse(host.memory())
        with patch.object(host.os, 'lstat', side_effect=FileNotFoundError):
            self.assertTrue(host.management_closed())
        with patch.object(host.os, 'lstat', side_effect=[FileNotFoundError, FileNotFoundError, object()]), \
                patch.object(host.os, 'access', return_value=True):
            self.assertFalse(host.management_closed())

    def test_revocation_during_media_hash_closes_before_ioctl(self):
        real = host.check_asset

        def revoke(*args, **kwargs):
            real(*args, **kwargs)
            if kwargs.get('image'):
                self.permit.unlink()

        self.mock(host, 'check_asset', side_effect=revoke)
        self.assertIn('host_files_missing', self.probe(review=True)['failed_checks'])
        self.api.assert_not_called()
        self.review.assert_not_called()

    def test_permit_is_fixed_short_lived_and_bound_to_local_authority(self):
        now = int(time.time())
        for changes in (dict(uid=True), dict(uid=os.getuid() + 1), dict(gid=os.getgid() + 1),
                        dict(nonce='short'), dict(version='future'), dict(boot_sha256='b' * 64),
                        dict(version='atrice.pilot.preflight/1'), dict(loader_sha256='b' * 64),
                        dict(bios_sha256=sha(MOCK_ROM)), dict(bios_sha256='f' * 64),
                        dict(plan_sha256='b' * 64), dict(qemu_sha256='b' * 64), dict(image_sha256='b' * 64),
                        dict(expires_at=now), dict(expires_at=now + 135), dict(not_before=now + 10),
                        dict(expires_at=now + host.WINDOW + 1), dict(not_before=False),
                        dict(route='remote'), dict(approved=True), dict(profile='ordinary'), dict(command='run')):
            with self.subTest(keys=changes.keys()):
                self.permit.write_bytes(canonical(dict(self.grant, **changes)))
                self.assertEqual(self.probe(review=True)['host'], 'blocked')
        for raw in (b'{}', b'{"v":1,"v":1}', b'x' * 2049, b'never-reveal', b'\xff'):
            self.permit.write_bytes(raw)
            self.probe()
        self.permit.unlink()
        self.probe()
        self.review.assert_not_called()
        self.api.assert_not_called()

    def test_no_unsafe_media_scratch_or_permissions(self):
        for path in (self.permit, self.image, self.rom, self.scratch, self.binary):
            mode = stat.S_IMODE(path.stat().st_mode)
            path.chmod(0o777 if path.is_dir() else 0o600)
            self.probe()
            path.chmod(mode)
            other = path.with_suffix('.backing')
            path.rename(other)
            path.symlink_to(other)
            self.probe()
            path.unlink()
            other.rename(path)
        marker = self.scratch / 'foreign'
        marker.touch()
        self.assertIn('scratch_occupied', self.probe()['failed_checks'])
        marker.unlink()
        with patch.object(host.os, 'fstatvfs', return_value=SimpleNamespace(f_flag=0, f_bavail=0, f_frsize=512)):
            self.assertIn('scratch_capacity', self.probe()['failed_checks'])
        self.image.with_suffix('.link').hardlink_to(self.image)
        self.probe()
        self.api.assert_not_called()

    def test_device_identity_and_only_api_version_ioctl(self):
        self.assertFalse(host.kvm_device(SimpleNamespace(st_mode=stat.S_IFREG, st_rdev=0)))
        info = SimpleNamespace(st_mode=stat.S_IFCHR, st_rdev=os.makedev(10, 232))
        self.assertTrue(host.kvm_device(info))
        with patch.object(host.os, 'open', return_value=777), patch.object(host.os, 'close') as close, \
                patch.object(host.os, 'fstat', return_value=info), patch.object(host.fcntl, 'ioctl') as ioctl:
            ioctl.return_value = 12
            self.api_impl()
            ioctl.assert_called_once_with(777, 0xAE00, 0)
            ioctl.return_value = 11
            with self.assertRaisesRegex(Denied, 'kvm_api'):
                self.api_impl()
            self.assertEqual(close.call_count, 2)

    api_impl = staticmethod(host.check_api)

    def test_approval_rechecks_boot_permit_image_and_workspace(self):
        for change in ('boot', 'permit', 'image', 'scratch', 'capabilities'):
            with self.subTest(change=change):
                def drift(*args, **kwargs):
                    if change == 'boot':
                        host.boot.return_value = 'e' * 64
                    elif change == 'permit':
                        self.permit.write_bytes(canonical(dict(self.grant, nonce='2' * 32)))
                    elif change == 'image':
                        self.image.chmod(0o640)
                    elif change == 'scratch':
                        (self.scratch / 'new').touch()
                    else:
                        self.checks['unprivileged_uid'] = False
                    return True
                self.review.side_effect = drift
                self.assertEqual(self.probe(review=True)['error'], 'host_changed')
                host.boot.return_value = 'a' * 64
                self.permit.write_bytes(canonical(self.grant))
                self.image.chmod(0o440)
                (self.scratch / 'new').unlink(missing_ok=True)
                self.checks['unprivileged_uid'] = True

    def test_even_owner_permit_cannot_substitute_a_different_image_or_the_fake_rom(self):
        self.image.chmod(0o600)
        self.image.write_bytes(b'wrong'.ljust(512, b'\0'))
        self.image.chmod(0o440)
        self.permit.write_bytes(canonical(dict(self.grant, image_sha256=sha(self.image.read_bytes()))))
        self.assertIn('permit_scope', self.probe()['failed_checks'])
        self.rom.chmod(0o600)
        self.rom.write_bytes(MOCK_ROM)
        self.rom.chmod(0o440)
        self.permit.write_bytes(canonical(dict(self.grant, bios_sha256=sha(MOCK_ROM))))
        self.assertIn('mock_firmware', self.probe()['failed_checks'])
        self.api.assert_not_called()

    def test_reject_script_and_privileged_file_even_when_pinned(self):
        with patch.object(host.os, 'getxattr', return_value=b'fixture'):
            self.assertIn('privileged_vmm', self.probe()['failed_checks'])
        with patch.object(host.os, 'getxattr', side_effect=PermissionError):
            self.assertIn('unknown_capabilities', self.probe()['failed_checks'])
        self.binary.write_bytes(b'#!fixture\n'.ljust(64))
        self.permit.write_bytes(canonical(dict(self.grant, qemu_sha256=sha(self.binary.read_bytes()))))
        self.assertIn('invalid_vmm', self.probe()['failed_checks'])
        self.api.assert_not_called()

    def group(self):
        group = self.base / 'cgroup'
        group.mkdir()
        self.mock(host, 'GROUP', new=group)
        for name, value in {**LIMITS, 'cgroup.type': 'domain', 'cgroup.freeze': '0', 'cgroup.procs': '',
                            'cgroup.events': 'populated 0\nfrozen 0', 'cgroup.kill': ''}.items():
            (group / name).write_text(value)
            (group / name).chmod(0o400)
        return group

    def test_full_staged_candidate_does_not_execute_or_authorize(self):
        group = self.group()
        with patch.object(entry.subprocess, 'Popen') as spawn:
            result = self.probe(4, loader=True)
        self.assertEqual(result['dispatch'], 'disabled')
        self.assertEqual(result['staging'], 'checked_only')
        self.assertEqual(result['loader_sha256'], self.grant['loader_sha256'])
        self.assertEqual((group / 'cgroup.procs').read_bytes(), b'')
        self.assertEqual(list(self.scratch.iterdir()), [])
        self.api.assert_called_once_with()
        spawn.assert_not_called()

    def test_limits_group_or_medium_cannot_be_assumed(self):
        group = self.group()
        for name, invalid in (('cgroup.procs', '1'), ('cgroup.events', 'populated 1'),
                              ('cgroup.freeze', '1'), ('cgroup.type', 'threaded'),
                              ('cpu.max', 'max 100000'), ('memory.max', 'max'),
                              ('memory.swap.max', '1'), ('pids.max', 'max')):
            with self.subTest(name=name):
                path = group / name
                before = path.read_bytes()
                path.chmod(0o600)
                path.write_text(invalid)
                path.chmod(0o400)
                self.assertEqual(self.probe(loader=True)['host'], 'blocked')
                path.chmod(0o600)
                path.write_bytes(before)
                path.chmod(0o400)
        (group / 'cgroup.kill').chmod(0o600)
        self.assertIn('manager_access', self.probe(loader=True)['failed_checks'])
        (group / 'cgroup.kill').chmod(0o400)
        (group / 'sibling').mkdir()
        self.assertIn('cgroup_busy', self.probe(loader=True)['failed_checks'])
        (group / 'sibling').rmdir()
        with patch.object(host, 'empty_group', side_effect=[1, 2]):
            self.assertIn('host_changed', self.probe(loader=True)['failed_checks'])
        with patch.object(host.os, 'memfd_create', side_effect=OSError('never-reveal')):
            self.assertEqual(self.probe(loader=True)['host'], 'blocked')
        self.api.assert_not_called()
