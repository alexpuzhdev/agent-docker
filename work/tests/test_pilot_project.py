"""Проверка синтетического проекта и неизменности роли заказчика."""

import hashlib
import json
import os
import subprocess

from fixture import StandCase, terms
from live import DISCOVER, pins
from pilot_helpers import CLI, PILOT, PilotTest
from pilot_spec import Denied, INPUT, canonical, original, project, verify


def candidate():
    return {**original(), 'retry.json': b'{"retry":[429,503]}\n'}


class ProjectTest(PilotTest):
    def test_public_plan_and_independent_compare(self):
        plan = self.call('plan')
        self.assertEqual(self.call('plan'), plan)
        policy = plan['plan']
        self.assertEqual(policy['files'], INPUT)
        self.assertEqual(policy['network'], 'no-nic')
        self.assertEqual(policy['route'], 'fixture-only')
        self.assertEqual([policy[k] for k in ('resume', 'publish', 'model_calls', 'delegations')], [False, False, 0, 0])
        self.assertEqual(policy['writable'], ['retry.json'])
        expected = json.dumps(policy, sort_keys=True, separators=(',', ':')).encode()
        self.assertEqual(plan['plan_sha256'], hashlib.sha256(expected).hexdigest())
        changes = {k: v.decode('ascii') for k, v in candidate().items()}
        report = self.call('compare', data=canonical(changes))['report']
        self.assertEqual(report, self.call('compare', data=(PILOT / 'candidate.json').read_bytes())['report'])
        self.assertEqual(report['failed_before'], [503])
        self.assertEqual(report['passed_after'], 6)
        self.assertEqual(report['before_sha256'], INPUT['retry.json'])
        self.assertEqual(report['after_sha256'], hashlib.sha256(candidate()['retry.json']).hexdigest())
        self.assertEqual(report['proposal_sha256'], hashlib.sha256(report['proposal'].encode()).hexdigest())
        self.assertEqual(report['proposal'].splitlines(), ['--- a/retry.json', '+++ b/retry.json',
                         '@@ -1 +1 @@', '-{"retry":[429]}', '+{"retry":[429,503]}'])
        self.assertLessEqual(len(canonical(report)), 2048)

    def test_reject_unknown_commands_and_inputs(self):
        for args in (('run',), ('approve',), ('launch',), ('preflight', '--force'),
                     ('review', '--approved'), ('rehearse', '--yes'), ('compare', '/tmp'),
                     ('plan', '--host', 'remote'), ('exec', 'never-reveal')):
            self.assertEqual(self.call(*args, rc=2)['error'], 'usage')
        valid = {k: v.decode('ascii') for k, v in candidate().items()}
        for raw in (b'', b'[]', b'\xff', b'never-reveal', b'{' * 1025, b'{"a":1,"a":2}', b'{"x":true}',
                    canonical(valid) + b'{}', canonical(valid) + b' ' * 1024,
                    canonical({**valid, 'checks.json': '[]'}), canonical({**valid, 'retry.json': '{}'}),
                    canonical({**valid, 'retry.json': '{"retry":[429,503,500]}\n'}),
                    canonical({**valid, '../key-marker': 'never-reveal'}),
                    canonical({**valid, 'instructions': 'https://example.invalid/never-reveal'}),
                    canonical({k: v.decode() for k, v in original().items()})):
            result = self.call('compare', data=raw, rc=3)
            self.assertIn('error', result)
            self.assertNotIn('report', result)
        self.assertFalse(list(self.base.iterdir()))

    def test_only_two_regular_files_and_exact_data(self):
        directory = self.base / 'example'
        directory.mkdir()
        for name, data in candidate().items():
            (directory / name).write_bytes(data)
        verify(project(directory))
        extra = directory / '.git'
        extra.mkdir()
        with self.assertRaisesRegex(Denied, 'unexpected_file'):
            project(directory)
        extra.rmdir()
        child = directory / 'retry.json'
        child.chmod(0o700)
        with self.assertRaisesRegex(Denied, 'invalid_file'):
            project(directory)
        child.chmod(0o600)
        backup = self.base / 'foreign'
        child.rename(backup)
        with self.assertRaisesRegex(Denied, 'missing_file'):
            project(directory)
        child.symlink_to(backup)
        with self.assertRaises(OSError):
            project(directory)
        child.unlink()
        child.hardlink_to(backup)
        with self.assertRaisesRegex(Denied, 'invalid_file'):
            project(directory)
        child.unlink()
        os.mkfifo(child)
        with self.assertRaisesRegex(Denied, 'invalid_file'):
            project(directory)
        child.unlink()
        child.write_bytes(b'x' * 257)
        with self.assertRaisesRegex(Denied, 'invalid_file'):
            project(directory)

    def test_worker_cannot_be_used_as_a_command_or_interactive_shell(self):
        process = subprocess.run([*CLI[:-1], PILOT / 'sealed_fixture.py', '--shell'],
                                 input=original()['retry.json'], capture_output=True, timeout=10)
        self.assertEqual((process.returncode, process.stdout, process.stderr), (70, b'', b''))

    def test_rehearsal_requires_isolated_startup(self):
        process = subprocess.run([CLI[0], '-S', '-B', PILOT, 'rehearse', self.run_dir],
                                 env={}, capture_output=True, timeout=10)
        self.assertEqual(process.returncode, 2)
        self.assertEqual(self.reply(process.stdout)['error'], 'isolated_python_required')
        self.assertFalse(self.run_dir.exists())


class WorkBoundaryTest(StandCase):
    def test_lifecycle_has_no_pilot_grant_or_implicit_upgrade(self):
        description = self.client.result(DISCOVER)
        self.assertEqual(description['methods'], ['describe', 'prepare', 'submit', 'lookup',
                                                  'status', 'requestCancel', 'result'])
        for name in ('preflight', 'rehearse', 'review', 'recover', 'compare', 'plan', 'run',
                     'loader-plan', 'loader-test', 'loader-check', 'loader-status', 'loader-withdraw',
                     'enroll', 'simulate', 'withdraw', 'reconcile', 'ubuntu-check', 'service'):
            self.client.call(dict(DISCOVER, method=name), 'unsupported_method')
        for fields in (dict(profile='kvm.offline'), dict(capability='pilot.run'), dict(network='proxy'),
                       dict(effects=['workspace.write'])):
            self.client.call(dict(terms(pins(self.pins)), **fields), 'unsupported_mode')
        self.client.call(dict(terms(pins(self.pins)), approved=True), 'invalid_request')
        self.counts(0, 0)
