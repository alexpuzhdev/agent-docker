from copy import deepcopy
import json
import subprocess
import sys
import unittest
from unittest.mock import patch

from fixture import STAND, WORK, StandCase, command, fingerprint, line, lookup, terms

sys.path.insert(0, str(WORK))
import contract
import customer


class DigestTest(unittest.TestCase):
    def test_public_vector_normalization_and_binding(self):
        example = json.loads((WORK / 'submit-v1.json').read_text())
        expected = 'sha256-v1:b111dcba51ad03fcb1fa9ef34b31f103c34f00eb48fcc77b49793a0e8381b139'
        self.assertEqual(example['digest'], expected)
        self.assertEqual(fingerprint(example), expected)
        wire = line(example).replace(b'"sample"', b'"s\\u0061mple"')
        original = contract.parse(wire)
        self.assertEqual(contract.digest(original), expected)
        retry = dict(reversed(list(example.items())), key='another', trace='new', attempt=55)
        self.assertEqual(contract.digest(contract.parse(line(retry))), expected)
        for name in set(original) - {'key', 'digest'}:
            changed = dict(original, **{name: None})
            self.assertNotEqual(contract.digest(changed), expected, name)


class ContractTest(StandCase):
    def test_no_implicit_fields_at_any_depth(self):
        req = command(self.client, self.pins)
        for field in req:
            missing = dict(req)
            del missing[field]
            expected = {'contract': 'unsupported_version', 'method': 'unsupported_method'}
            self.client.call(missing, expected.get(field, 'invalid_request'))
        for name in ('vm', 'label', 'path', 'folder', 'project', 'principal', 'provider', 'token',
                     'session_id', 'approved', 'role', 'grant', 'command', 'generation', 'fence',
                     'git_key', 'repo', 'shell', 'mode', 'output', 'url'):
            for where in (None, 'limits', 'input'):
                bad = deepcopy(req)
                (bad[where] if where else bad)[name] = '/private/customer-a.cap'
                self.client.call(bad, 'invalid_request')
        self.client.call(dict(req, target='../sample'), 'invalid_request')
        self.client.call(dict(req, input=dict(req['input'], case='$(exit 8)')), 'invalid_request')
        self.counts(0, 1)

    def test_strict_json_and_stream_framing(self):
        req = command(self.client, self.pins)
        valid = line(req)
        malformed = [
            b'\n', b'{}\xff\n', b'[]\n', b'{} {}\n', b'[' * 2000 + b']' * 2000 + b'\n',
            valid.replace(b'"sample"', b'"\\ud800"'),
            valid.replace(b'"target":', b'"t\\u0061rget":"other","target":'),
            valid.replace(b'"revision":', b'"revision":"r2","revision":'),
            valid.replace(b'"runtime_s": 2', b'"runtime_s": 2.0'),
            valid.replace(b'"runtime_s": 2', b'"runtime_s": NaN'),
            valid.replace(b'"runtime_s": 2', b'"runtime_s": 2e-100'),
        ]
        for data in malformed:
            self.assertNotEqual(data, valid)
            self.client.call(data, 'invalid_request')
        self.counts(0, 1)
        self.client.send(valid + line(lookup(self.pins, req)) * 5)
        receipt = self.client.read()['result']
        for _ in range(5):
            self.assertEqual(receipt, self.client.read()['result'])
        self.counts(1, 0)

    def test_truncated_or_oversized_frame_cannot_dispatch_or_resynchronize(self):
        req = command(self.client, self.pins)
        for data in (line(req).rstrip(), b' ' * 8192 + line(req)):
            with self.cap.open('rb') as cap:
                run = subprocess.run([*STAND, 'serve', self.root, str(cap.fileno())],
                                     pass_fds=(cap.fileno(),), input=data, capture_output=True, timeout=10)
            self.assertEqual(run.returncode, 2)
            self.assertEqual(json.loads(run.stdout)['error'], 'invalid_request')
            self.assertEqual(run.stderr, b'')
        self.counts(0, 1)

    def test_no_type_coercion(self):
        req = command(self.client, self.pins)
        for patch_data in (
            {'attempt': 0}, {'trace': 'a\n'}, {'attempt': True}, {'key': ''}, {'key': 'k' * 129},
            {'epoch': 2**53}, {'epoch': True}, {'expires_at': -1}, {'expires_at': None},
            {'target': ['sample']}, {'limits': {'runtime_s': 1}}, {'input': None}, {'effects': {}},
            {'limits': dict(req['limits'], model_calls=False)}, {'digest': req['digest'].upper()},
        ):
            self.client.call(dict(req, **patch_data), 'invalid_request')
        self.counts(0, 1)

    def test_expiry_boundary_budget_and_replay(self):
        # Только тест подменяет часы. В протоколе подставить время нельзя.
        with self.cap.open('rb') as cap:
            def invoke(req, now):
                with patch.object(customer.time, 'time', return_value=now):
                    return customer.handle(self.root, cap.fileno(), contract.parse(line(req)))['result']

            def prepare(key):
                form = terms(self.pins)
                return dict(form, method='submit', key=key, **invoke(form, 1000))

            with patch.object(customer, 'MAX_PENDING', 2):
                first, second = prepare('one'), prepare('two')
                self.assertEqual(first['expires_at'], 1060)
                with self.assertRaisesRegex(contract.Refusal, 'capacity'):
                    prepare('three')
            with self.assertRaisesRegex(contract.Refusal, 'expired'):
                invoke(first, 999)
            receipt = invoke(first, 1059)
            with patch.object(customer, 'MAX_TASKS', 1):
                with self.assertRaisesRegex(contract.Refusal, 'capacity'):
                    invoke(second, 1059)
            self.counts(1, 1)
            with self.assertRaisesRegex(contract.Refusal, 'expired'):
                invoke(second, 1060)
            self.assertEqual(invoke(first, 2000), receipt)
            self.assertEqual(invoke(lookup(self.pins, first), 2000), receipt)
            invoke(terms(self.pins), 2001)
            self.counts(1, 1)
