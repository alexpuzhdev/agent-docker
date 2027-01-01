"""Диагностический допуск Ubuntu. Все пути, файлы и полномочия подготовлены в тесте."""

from contextlib import contextmanager, ExitStack
import os
from pathlib import Path
import time
from unittest.mock import patch

from service_helpers import ServiceCase
import a27_policy as policy
import a27_ubuntu as ubuntu
import pilot_host as host
from pilot_spec import Denied, canonical, plan, sha


class UbuntuReview(ServiceCase):
    def setUp(self):
        super().setUp()
        stack = ExitStack()
        self.addCleanup(stack.close)
        # Свои каталоги и симуляция проверяющего владельца. Устройств и root нет.
        self.pool = self.run_dir
        self.bin = self.base / 'bin'
        self.lib = self.base / 'lib'
        self.bin.mkdir()
        self.lib.mkdir()
        (self.pool / 'scratch').mkdir(mode=0o700)
        self.image.chmod(0o440)
        firmware = self.pool / 'bios.bin'
        firmware.write_bytes(b'fixture'.ljust(65536, b'\0'))
        firmware.chmod(0o440)
        executable = self.bin / host.QEMU
        executable.write_bytes(b'\x7fELF\x02\x01\x01'.ljust(16, b'\0') + b'\x03\0\x3e\0' + bytes(44))
        executable.chmod(0o700)
        (self.lib / 'os-release').write_bytes(b'ID=ubuntu\nVERSION_ID="24.04"\n')
        now = int(time.time())
        self.permit = self.pool / 'permit.json'
        self.approval = self.pool / 'service-review.json'
        self.grant = dict(version='atrice.pilot.preflight/2', uid=os.getuid(), gid=os.getgid(),
                          boot_sha256='a'*64, plan_sha256=plan()['plan_sha256'],
                          loader_sha256=policy.specification()['recipe']['loader_sha256'],
                          bios_sha256=sha(firmware.read_bytes()), qemu_sha256=sha(executable.read_bytes()),
                          image_sha256=sha(self.image.read_bytes()), nonce='1'*32,
                          not_before=now-1, expires_at=now+500)
        self.permit.write_bytes(canonical(self.grant))
        self.permit.chmod(0o640)
        self.review = dict(version='atrice.pilot.service-review/1', scope='diagnostics-only',
                           service_sha256=policy.specification()['service_sha256'],
                           permit_sha256=sha(self.permit.read_bytes()))
        self.approval.write_bytes(canonical(self.review))
        self.approval.chmod(0o640)

        @contextmanager
        def directory(path):
            locations = {host.POOL: self.pool, host.BIN: self.bin, Path('/usr/lib'): self.lib}
            with ubuntu.opened(locations[path], directory=True) as fd:
                yield fd

        stack.enter_context(patch.object(host, 'system_directory', directory))
        stack.enter_context(patch.object(host, 'trusted'))
        stack.enter_context(patch.object(host, 'boot', return_value='a'*64))
        stack.enter_context(patch.object(host, 'management_closed', return_value=True))
        stack.enter_context(patch.object(host, 'memory', return_value=True))
        stack.enter_context(patch.object(os, 'uname', return_value=os.uname_result(
            ('Linux', 'fixture', '6.8.0-100-generic', 'test', 'x86_64'))))
        self.group = stack.enter_context(patch.object(host, 'empty_group', return_value=1234))
        for name in ('inventory', 'check_api'):
            stack.enter_context(patch.object(host, name, side_effect=AssertionError('device probe')))
        stack.enter_context(patch('subprocess.Popen', side_effect=AssertionError('spawn')))
        original = os.open

        def read_only(name, flags, *args, **kwargs):
            self.assertNotIn('/dev/kvm', str(name))
            self.assertEqual(flags & (os.O_WRONLY | os.O_RDWR | os.O_TRUNC | os.O_CREAT), 0)
            return original(name, flags, *args, **kwargs)

        stack.enter_context(patch.object(os, 'open', side_effect=read_only))

    def test_checked_inputs_are_static_only(self):
        answer = ubuntu.inspect()
        self.assertEqual(answer['review'], 'static_only')
        self.assertIn('physical_dispatch_disabled', answer['outstanding'])
        self.assertIn('real_isolation_unmeasured', answer['outstanding'])
        self.assertEqual(self.group.call_count, 2)

    def test_review_has_its_own_scope_revision_and_byte_exact_permit(self):
        for changes in (dict(scope='approve'), dict(version='future'), dict(launch=True),
                        dict(service_sha256='f'*64), dict(permit_sha256='a'*64)):
            self.approval.write_bytes(canonical(dict(self.review, **changes)))
            with self.assertRaisesRegex(Denied, 'review_mismatch'):
                ubuntu.inspect()
        self.approval.write_bytes(canonical(self.review))
        self.permit.write_bytes(canonical(self.grant) + b'\n')
        with self.assertRaisesRegex(Denied, 'review_mismatch'):
            ubuntu.inspect()
        self.assertEqual(self.group.call_count, 0)

    def test_expired_diagnostics_and_changed_group_are_blockers(self):
        with patch.object(time, 'time', return_value=self.grant['expires_at']):
            with self.assertRaisesRegex(Denied, 'permit_expired'):
                ubuntu.inspect()
        self.group.side_effect = [1234, 1235]
        with self.assertRaisesRegex(Denied, 'host_changed'):
            ubuntu.inspect()

    def test_approval_disappearing_before_return_is_not_success(self):
        verify = host.check_asset

        def drop(*args, **kwargs):
            data = verify(*args, **kwargs)
            if args[1] == 'bios.bin':
                self.approval.unlink()
            return data

        with patch.object(host, 'check_asset', side_effect=drop), self.assertRaises(FileNotFoundError):
            ubuntu.inspect()
