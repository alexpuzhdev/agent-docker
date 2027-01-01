from fixture import StandCase, command, lookup, terms
from live import DISCOVER, cancel, live_task, pins


class UpgradeTest(StandCase):
    def test_schema_upgrade_joins_the_submit_transaction_and_preserves_v1(self):
        old = command(self.client, self.pins, 'old')
        receipt = self.client.result(old)
        old_pending = command(self.client, self.pins, 'old.pending')
        base = pins(self.pins)
        new = command(self.client, base, 'new')
        self.assertEqual(self.sql('PRAGMA user_version'), [(1,)])
        self.sql("""CREATE TRIGGER fault BEFORE UPDATE ON tasks BEGIN
                    SELECT RAISE(ABORT, 'must not escape'); END""")
        self.client.call(new, 'unavailable')
        self.counts(1, 2)
        self.assertEqual(self.sql('PRAGMA user_version'), [(1,)])
        self.assertFalse(self.sql("SELECT name FROM sqlite_master WHERE name LIKE 'work_%'"))
        self.assertNotIn('extension', [row[1] for row in self.sql('PRAGMA table_info(tasks)')])
        self.sql('DROP TRIGGER fault')
        adopted = self.client.result(new)
        self.assertEqual(self.sql('PRAGMA user_version'), [(2,)])
        after = self.connect()
        self.assertEqual(after.result(old), receipt)
        self.assertEqual(after.result(lookup(self.pins, old)), receipt)
        self.assertEqual(after.result(old_pending)['state'], 'accepted')
        self.assertEqual(after.result(new), adopted)
        self.assertEqual(after.result(dict(lookup(base, new), for_method='submit')), adopted)
        self.assertEqual(self.sql('PRAGMA integrity_check'), [('ok',)])
        self.assertEqual(self.sql('PRAGMA foreign_key_check'), [])
        self.counts(3, 0)

    def test_no_second_assignment_across_keys_and_prepared_generations(self):
        first = command(self.client, pins(self.pins), 'first')
        next_base = pins(dict(self.pins, target='shared'), generation=3, fence=8)
        other = command(self.client, next_base, 'other')
        receipt = self.client.result(first)
        self.client.call(other, 'assignment_conflict')
        self.client.call(terms(next_base), 'assignment_conflict')
        self.client.call(dict(other, key=first['key']), 'key_conflict')
        self.assertEqual(self.client.result(first), receipt)
        self.counts(1, 1)
        self.assertEqual(self.sql('SELECT count(*) FROM work_jobs'), [(1,)])

    def test_no_implicit_selection_or_hidden_operator_fields(self):
        self.assertEqual(self.client.result(DISCOVER)['cancel'], 'durable_intent')
        base = pins(self.pins)
        for name in ('target', 'instance', 'subject', 'epoch', 'assignment', 'generation', 'fence'):
            body = terms(base)
            del body[name]
            self.client.call(body, 'invalid_request')
        for val in (True, 0, -1, '1', 2**53):
            self.client.call(terms(dict(base, generation=val)), 'invalid_request')
            self.client.call(terms(dict(base, fence=val)), 'invalid_request')
        for name in ('path', 'operator', 'owner', 'decision', 'state', 'stop_proof', 'report', 'delivery'):
            self.client.call(dict(terms(base), **{name: 'ignored'}), 'invalid_request')
        self.counts(0, 0)

    def test_shared_target_and_key_do_not_confer_cross_subject_rights(self):
        other = self.connect(self.root / 'customer-b.cap')
        a = pins(self.client.pins('shared'))
        b = pins(other.pins('shared'))
        first, _, owner = live_task(self.client, a)
        second, _, peer = live_task(other, b)
        self.assertEqual(first['key'], second['key'])
        self.assertNotEqual(owner['task'], peer['task'])
        for intent in (cancel(owner), dict(owner, method='result', if_version=1),
                       dict(owner, method='status')):
            other.call(intent, 'forbidden')
            other.call(dict(intent, subject=b['subject']), 'task_not_found')
        other.result(cancel(peer))
        self.assertEqual(self.client.result(dict(owner, method='status'))['cancel'], 'none')
        self.assertEqual(other.result(dict(peer, method='status'))['cancel'], 'pending')
        self.counts(2, 0)
