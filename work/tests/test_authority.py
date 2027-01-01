import os
import shutil
import sqlite3
import subprocess

from fixture import DESCRIBE, STAND, StandCase, command, fingerprint, line, lookup, terms


class AuthorityTest(StandCase):
    def test_describe_is_scoped_and_closed(self):
        result = self.client.result(DESCRIBE)
        self.assertEqual(result['methods'], ['describe', 'prepare', 'submit', 'lookup', 'status'])
        self.assertEqual(result['capability'], 'synthetic.check')
        self.assertEqual((result['profile'], result['network'], result['effects']), ('synthetic', 'deny', []))
        self.assertEqual((result['model_calls'], result['delegations']), (0, 0))
        self.assertEqual([t['alias'] for t in result['targets']], ['sample', 'shared'])
        for name in ('grant', 'grants', 'revoke', 'approve', 'reject', 'resolve', 'release_session',
                     'manager', 'shell', 'start_task', 'submit_task', 'call', 'cancel', 'requestCancel',
                     'result', 'read', 'list', 'update', 'init', '__dict__', 'Submit'):
            self.client.call(dict(DESCRIBE, method=name), 'unsupported_method')
        self.client.call(dict(DESCRIBE, contract='atrice.work/1.1'), 'unsupported_version')
        self.counts(0, 0)

    def test_private_capability_required_and_rechecked(self):
        self.assertEqual(self.root.stat().st_mode & 0o777, 0o700)
        for path in self.root.iterdir():
            self.assertEqual(path.stat().st_mode & 0o777, 0o600)
        # Даже точная копия байтов, не переданная как дескриптор выдачи стенда, непригодна.
        other = self.root / 'unrelated'
        shutil.copy(self.cap, other)
        self.connect(other).call(DESCRIBE, 'forbidden')
        run = subprocess.run([*STAND, 'serve', self.root, '80'], input=line(DESCRIBE), timeout=10,
                             capture_output=True, check=True, env={'PATH': '/usr/bin', 'USER': 'operator'})
        self.assertEqual(run.stderr, b'')
        self.assertIn(b'"error":"forbidden"', run.stdout)
        req = command(self.client, self.pins)
        saved = self.client.result(req)
        self.cap.chmod(0o640)
        self.client.call(lookup(self.pins, req), 'forbidden')
        self.cap.chmod(0o600)
        self.assertEqual(self.client.result(req), saved)
        self.cap.write_bytes(b'0' * 32)
        self.client.call(DESCRIBE, 'forbidden')
        self.cap.unlink()
        self.client.call(req, 'forbidden')

    def test_subject_cannot_be_selected_by_the_caller_even_on_shared_target(self):
        a = self.client
        b = self.connect(self.root / 'customer-b.cap')
        pa, pb = a.pins('shared'), b.pins('shared')
        self.assertEqual(pa['instance'], pb['instance'])
        self.assertNotEqual(pa['subject'], pb['subject'])
        self.assertEqual([t['alias'] for t in b.result(DESCRIBE)['targets']], ['other', 'shared'])
        a.call(terms(dict(pa, target='other')), 'forbidden')
        b.call(terms(dict(pb, target='sample')), 'forbidden')
        req = command(a, pa)
        b.call(req, 'forbidden')
        copied = dict(req, subject=pb['subject'])
        b.call(dict(copied, digest=fingerprint(copied)), 'invalid_projection')
        saved = a.result(req)
        b.call(lookup(pa, req), 'forbidden')
        b.call(lookup(pb, req), 'not_found')
        status = dict(pa, task=saved['task'], method='status')
        b.call(status, 'forbidden')
        b.call(dict(status, subject=pb['subject']), 'task_not_found')
        a.call(dict(status, target='sample'), 'task_not_found')
        own = command(b, pb, req['key'])
        self.assertNotEqual(b.result(own)['task'], saved['task'])
        b.call(lookup(pb, req), 'key_conflict')
        self.assertEqual(a.result(status), saved)
        self.counts(2, 0)

    def test_scope_removed_between_prepare_submit_and_read(self):
        one = command(self.client, self.pins)
        pending = command(self.client, self.pins, 'pending')
        saved = self.client.result(one)
        self.sql('DELETE FROM targets WHERE subject=? AND alias=?', (self.pins['subject'], 'sample'))
        for request in (terms(self.pins), one, pending, lookup(self.pins, one),
                        dict(self.pins, task=saved['task'], method='status')):
            self.client.call(request, 'forbidden')
        self.assertEqual([t['alias'] for t in self.client.result(DESCRIBE)['targets']], ['shared'])
        self.counts(1, 1)

    def test_revision_policy_budget_and_epoch_are_not_cached(self):
        req = command(self.client, self.pins)
        query = lookup(self.pins, req)
        self.sql("UPDATE targets SET revision='r2'")
        self.client.call(req, 'stale_revision')
        self.sql("UPDATE targets SET revision='r1', policy_rev='p2'")
        self.client.call(req, 'stale_policy')
        self.sql("UPDATE targets SET policy_rev='p1', max_runtime_s=1")
        self.client.call(req, 'unsupported_mode')
        self.counts(0, 1)
        self.sql('UPDATE targets SET max_runtime_s=5')
        saved = self.client.result(req)
        status = dict(self.pins, task=saved['task'], method='status')
        self.sql("UPDATE targets SET revision='r2'")
        for request in (req, query, status):
            self.client.call(request, 'stale_revision')
        epoch = self.pins['epoch'] % 9007199254740991 + 1
        self.sql('UPDATE identity SET epoch=?', (epoch,))
        for request in (terms(self.pins), req, query, status, dict(query, key='not-yet')):
            self.client.call(request, 'stale_epoch')
        self.assertEqual(self.client.pins()['epoch'], epoch)
        self.client.call(dict(query, epoch=epoch), 'stale_epoch')
        self.client.call(dict(query, epoch=epoch, key='not-yet'), 'not_found')
        self.client.call(dict(query, instance='ins_' + '0' * 32), 'wrong_instance')
        self.counts(1, 0)

    def test_projection_cannot_be_retargeted_even_with_valid_new_fingerprint(self):
        req = command(self.client, self.pins)
        for patch in ({'target': 'shared'}, {'limits': dict(req['limits'], runtime_s=1)},
                      {'input': dict(req['input'], case='replay')},
                      {'snapshot_ref': 'view_' + '0' * 32}, {'expires_at': req['expires_at'] - 1}):
            altered = dict(req, **patch)
            self.client.call(altered, 'digest_mismatch')
            self.client.call(dict(altered, digest=fingerprint(altered)), 'invalid_projection')
        self.client.call(dict(req, expires_at=1), 'expired')
        self.counts(0, 1)
        self.client.result(req)
        self.counts(1, 0)

    def test_only_supported_mode_can_be_prepared_or_accepted(self):
        req = command(self.client, self.pins)
        changes = [
            {'profile': 'draft.local'}, {'capability': 'shell'}, {'network': 'allow'},
            {'effects': ['workspace.write']}, {'input': dict(req['input'], case='unknown')},
            *[{'limits': dict(req['limits'], **{k: v})} for k, v in
              (('model_calls', 1), ('delegations', 1), ('runtime_s', 0), ('runtime_s', 6))],
        ]
        for change in changes:
            self.client.call(dict(terms(self.pins), **change), 'unsupported_mode')
            altered = dict(req, **change)
            self.client.call(dict(altered, digest=fingerprint(altered)), 'unsupported_mode')
        self.counts(0, 1)

    def test_private_state_required_no_fallback_to_other_database(self):
        self.db.chmod(0o640)
        self.client.call(DESCRIBE, 'unavailable')
        self.db.chmod(0o600)
        other = self.db.with_suffix('.foreign')
        with sqlite3.connect(other) as db:
            db.execute('CREATE TABLE secrets(name TEXT)')
        db.close()
        other.chmod(0o600)
        original = other.read_bytes()
        self.db.rename(self.db.with_suffix('.saved'))
        self.db.symlink_to(other)
        self.client.call(DESCRIBE, 'unavailable')
        self.db.unlink()
        os.link(other, self.db)
        self.client.call(DESCRIBE, 'unavailable')
        other.unlink()
        self.client.call(DESCRIBE, 'unavailable')
        self.assertEqual(self.db.read_bytes(), original)
