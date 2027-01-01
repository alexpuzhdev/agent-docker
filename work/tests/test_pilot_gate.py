"""Все положительные факты хоста подставные. Вызова реального KVM в тестах нет."""

from contextlib import redirect_stdout
import io
import json
import os
import stat
from types import SimpleNamespace
import time
from unittest.mock import patch

from pilot_helpers import PilotTest, entry
import pilot_host as host
from pilot_spec import Denied, canonical, plan, sha


class HostGateTest(PilotTest):
    def setUp(self):
        super().setUp()
        self.pool = self.base / 'pool'
        self.pool.mkdir()
        self.scratch = self.pool / 'scratch'
        self.scratch.mkdir(mode=0o700)
        self.image = self.pool / 'base.raw'
        self.image.write_bytes(b'x' * 512)
        self.image.chmod(0o440)
        self.binary = self.base / host.QEMU
        self.binary.write_bytes(b'inert bytes, never executed')
        self.binary.chmod(0o750)
        self.permit = self.pool / 'permit.json'
        now = int(time.time())
        self.grant = dict(version='atrice.pilot.preflight/1', uid=os.getuid(), gid=os.getgid(),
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

    def probe(self, expected=3, review=False):
        output = io.StringIO()
        mask = os.umask(0o077)
        try:
            with redirect_stdout(output):
                code = entry.main(['review' if review else 'preflight'])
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
        for path in (self.permit, self.image, self.scratch, self.binary):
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
