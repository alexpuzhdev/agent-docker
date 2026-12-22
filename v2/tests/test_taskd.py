"""Тесты сервиса задач Atrice (v2/taskd) и гостевых операций task-*.

Сервисные тесты работают без гостя. Тесты стенда запускают настоящую
гостевую службу v2/session-responder.py в процессе, свой сервер tmux и
подставной claude (taskd.stand_worker) с настоящим хуком v2/task-hook.py.
Реальных моделей, ключей и ВМ нет.
"""

import ast
import json
import os
import re
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from typing import Any
from unittest.mock import patch

V2 = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(V2))

from taskd import contract  # noqa: E402
from taskd.claude_probe import FlagReport  # noqa: E402
from taskd.dispatcher import Dispatcher, DispatcherBusy  # noqa: E402
from taskd.guest import Delivery  # noqa: E402
from taskd.policy import Principals  # noqa: E402
from taskd.service import TaskService  # noqa: E402
from taskd.store import TaskStore  # noqa: E402
from pilot.service import SensitiveText  # noqa: E402

HAS_TMUX = shutil.which('tmux') is not None
PRINCIPAL = 'qwen-host'


def principals(max_sessions=2, max_revisions=1):
    return Principals({'principals': {
        PRINCIPAL: {'vms': {'vm-07': {'projects': {'atrice': '/home/agent/atrice'}, 'max_sessions': max_sessions}},
                    'max_revisions': max_revisions},
        'other-host': {'vms': {'vm-08': {'projects': {'atrice': '/home/agent/atrice'}}}}}})


class RecordingExecutor:
    """Исполнитель без гостя: записывает обращения."""

    def __init__(self):
        self.calls = []

    def deliver(self, *arguments, **options):
        self.calls.append(('deliver', arguments))
        raise AssertionError('доставка без подтверждения')

    def status(self, task, session):
        self.calls.append(('status', task['task_id']))
        return {'markers': {}, 'exists': False, 'alive': True}, b''

    def cancel(self, task, session, not_after):
        self.calls.append(('cancel', task['task_id']))
        return {'ok': True, 'alive': False}

    def sessions(self, sessions):
        return {'sessions': []}


class ServiceCase(unittest.TestCase):
    def setUp(self):
        self.root = Path(tempfile.mkdtemp(prefix='taskd-test-'))
        self.store = TaskStore(self.root / 'orchestrator' / 'tasks.db')
        self.service = TaskService(self.store, principals(), SensitiveText(['sk-corp-secret-key', 'llm.corp.example']))

    def tearDown(self):
        shutil.rmtree(self.root, ignore_errors=True)

    def start(self, principal=PRINCIPAL, **arguments):
        arguments.setdefault('request_id', 'request-%d' % len(self.store.all('SELECT * FROM requests')))
        arguments.setdefault('instructions', 'Проверь модуль')
        return self.service.call(principal, 'start_task', arguments)

    def new_session(self, label='audit-a', **arguments):
        return self.start(vm='vm-07', project='atrice', label=label, **arguments)

    def complete(self, task_id):
        """Довести задачу до completed без гостя (для проверок доработок)."""
        with self.store.transaction() as connection:
            task = self.store.task(task_id, connection)
            self.store.move(connection, task_id, task['state'], 'completed', 'test',
                            report=json.dumps({'outcome': 'done', 'summary': 'ok', 'findings': [], 'links': []}))
            self.store.update_session(connection, task['session_id'], status='live', hook_state='idle')


class ContractTest(unittest.TestCase):
    def test_identifiers(self):
        task_id = contract.new_task_id()
        self.assertRegex(task_id, contract.TASK_ID)
        self.assertLess(contract.new_task_id(1), contract.new_task_id(2))  # упорядочены по времени
        self.assertRegex(contract.new_session_name(), contract.SESSION_NAME)
        self.assertRegex(contract.new_conversation_id(), contract.CONVERSATION_ID)

    def test_schema_rejects_unknown_fields_and_bad_ids(self):
        for arguments in ({'request_id': 'abcdefgh', 'instructions': 'x', 'shell': 'rm -rf /'},
                          {'request_id': 'short', 'instructions': 'x'},
                          {'request_id': 'abcdefgh', 'instructions': 'x', 'session_id': 'vm-07:claude-0123456789abcdef'}):
            with self.assertRaises(contract.SchemaViolation):
                contract.check_call('start_task', arguments)

    def test_pointer_is_one_fixed_line(self):
        assignment = contract.Assignment(contract.new_task_id(), contract.new_nonce(), 'текст\nс переводами')
        self.assertNotIn('\n', assignment.pointer())
        self.assertNotIn('текст', assignment.pointer())
        self.assertIn(assignment.nonce, assignment.document())

    def test_report_validation(self):
        task_id, nonce = contract.new_task_id(), contract.new_nonce()
        good = {'task_id': task_id, 'nonce': nonce, 'outcome': 'done', 'summary': 'итог\x1b[2J',
                'findings': [{'severity': 'low', 'title': 't', 'line': 3}], 'links': [{'kind': 'commit', 'ref': 'abc'}]}
        clean = contract.ReportValidator().validate(json.dumps(good).encode(), task_id, nonce)
        self.assertNotIn('\x1b', clean['summary'])
        cases = {
            'task-mismatch': dict(good, task_id=contract.new_task_id()),
            'nonce-mismatch': dict(good, nonce='0' * 32),
            'schema': dict(good, extra='x'),
        }
        for code, report in cases.items():
            with self.assertRaises(contract.ReportProblem) as caught:
                contract.ReportValidator().validate(json.dumps(report).encode(), task_id, nonce)
            self.assertEqual(caught.exception.code, code)
        for data, code in ((b'{', 'not-json'), (b' ' * (contract.REPORT_LIMIT + 1), 'too-large'),
                           (json.dumps(dict(good, findings=[{'severity': 'fatal', 'title': 'x'}])).encode(), 'schema'),
                           (json.dumps(dict(good, links=[{'kind': 'push', 'ref': 'x'}])).encode(), 'schema')):
            with self.assertRaises(contract.ReportProblem) as caught:
                contract.ReportValidator().validate(data, task_id, nonce)
            self.assertEqual(caught.exception.code, code)


class PermissionsTest(ServiceCase):
    def test_unknown_principal_sees_nothing(self):
        self.assertEqual(self.service.call('intruder', 'list_sessions', {})['error'], 'forbidden')
        self.assertEqual(self.new_session(principal='intruder')['error'], 'forbidden')

    def test_vm_and_project_outside_grant(self):
        self.assertEqual(self.start(vm='vm-08', project='atrice', label='x')['error'], 'forbidden')
        self.assertEqual(self.start(vm='vm-07', project='secret', label='x')['error'], 'forbidden')
        self.assertEqual(self.service.call(PRINCIPAL, 'list_sessions', {'vm': 'vm-08'})['error'], 'forbidden')

    def test_other_principal_cannot_see_or_use_tasks_and_sessions(self):
        task = self.new_session()
        self.assertTrue(task['ok'], task)
        self.assertEqual(self.service.call('other-host', 'get_task', {'task_id': task['task_id']})['error'],
                         'unknown-task')
        self.assertEqual(self.start(principal='other-host', session_id=task['session_id'])['error'],
                         'unknown-session')
        self.assertEqual(self.service.call('other-host', 'list_sessions', {})['sessions'], [])

    def test_instructions_with_model_secrets_or_controls_are_refused_and_not_audited(self):
        for text in ('используй ключ sk-corp-secret-key', 'адрес https://llm.corp.example/v1', 'текст\x1b[2J',
                     'скрыто‮'):
            self.assertEqual(self.new_session(instructions=text)['error'], 'instructions-rejected')
        dump = json.dumps(self.store.audit_records(), ensure_ascii=False)
        self.assertNotIn('sk-corp-secret-key', dump)
        self.assertNotIn('llm.corp.example', dump)

    def test_bad_target_combinations(self):
        self.assertEqual(self.start(vm='vm-07', project='atrice')['error'], 'bad-target')
        task = self.new_session()
        self.assertEqual(self.start(session_id=task['session_id'], label='x')['error'], 'bad-target')
        self.assertEqual(self.start(revision_of=task['task_id'], vm='vm-07')['error'], 'bad-target')


class IdempotencyTest(ServiceCase):
    def test_same_request_same_task_and_conflict_on_other_body(self):
        first = self.new_session(request_id='qwen-step-001')
        again = self.new_session(request_id='qwen-step-001')
        self.assertEqual(again['task_id'], first['task_id'])
        self.assertTrue(again['duplicate'])
        self.assertEqual(len(self.store.all('SELECT * FROM sessions')), 1)
        self.assertEqual(self.new_session(request_id='qwen-step-001', instructions='другое')['error'],
                         'request-conflict')

    def test_unique_label_without_session_limit(self) -> None:
        self.new_session('audit-a')
        self.assertEqual(self.new_session('audit-a')['error'], 'label-taken')
        self.new_session('audit-b')
        self.assertTrue(self.new_session('audit-c')['ok'])

    def test_reject_releases_reserved_session(self):
        task = self.new_session('audit-a')
        self.service.reject('operator', task['task_id'], 'не сейчас')
        self.assertEqual(self.store.session(task['session_id'])['status'], 'released')
        self.assertTrue(self.new_session('audit-a')['ok'])


class ApprovalTest(ServiceCase):
    def test_nothing_reaches_guest_without_approval(self):
        executor = RecordingExecutor()
        dispatcher = Dispatcher(self.store, principals(), executor, contract.ReportValidator(), refresh_seconds=0)
        task = self.new_session()
        for _ in range(3):
            dispatcher.step()
        self.assertEqual(self.store.task(task['task_id'])['state'], 'awaiting_approval')
        self.assertFalse([call for call in executor.calls if call[0] == 'deliver'])

    def test_revision_needs_completed_parent_limit_and_approval(self):
        task = self.new_session()
        self.assertEqual(self.start(revision_of=task['task_id'])['error'], 'revision-not-allowed')
        self.complete(task['task_id'])
        revision = self.start(revision_of=task['task_id'], instructions='исправь')
        self.assertEqual(revision['state'], 'awaiting_approval')
        self.assertEqual(revision['session_id'], task['session_id'])
        self.complete(revision['task_id'])
        self.assertEqual(self.start(revision_of=task['task_id'], instructions='ещё')['error'], 'revision-limit')
        self.assertEqual(self.start(principal='other-host', revision_of=task['task_id'])['error'], 'unknown-task')

    def test_operator_decisions_need_the_right_state(self):
        task = self.new_session()
        self.service.approve('operator', task['task_id'])
        with self.assertRaises(Exception) as caught:
            self.service.approve('operator', task['task_id'])
        self.assertIn('wrong-state', repr(caught.exception.code))
        self.service.cancel('operator', task['task_id'])
        self.assertEqual(self.store.task(task['task_id'])['state'], 'cancelled')


class AuditTest(ServiceCase):
    def test_chain_and_tamper_detection(self):
        task = self.new_session()
        self.service.approve('operator', task['task_id'])
        self.assertTrue(self.store.verify_audit())
        operations = [record['operation'] for record in self.store.audit_records()]
        self.assertEqual(operations, ['start_task', 'approve'])
        self.assertNotIn('Проверь модуль', json.dumps(self.store.audit_records(), ensure_ascii=False))
        connection = sqlite3.connect(self.store.path)
        connection.execute("UPDATE audit SET principal = 'someone' WHERE seq = 1")
        connection.commit()
        connection.close()
        self.assertFalse(self.store.verify_audit())

    def test_store_files_are_private(self):
        self.assertEqual(os.stat(self.store.path).st_mode & 0o777, 0o600)
        self.assertEqual(os.stat(self.store.path.parent).st_mode & 0o777, 0o700)


@unittest.skipUnless(HAS_TMUX, 'нужен tmux')
class StandCase(unittest.TestCase):
    def setUp(self):
        from taskd.stand import Stand
        self.stand = Stand()

    def tearDown(self):
        self.stand.close()

    def approve_new(self, label='audit-a', instructions='Проверь модуль', **arguments):
        task = self.stand.call('start_task', request_id='req-' + label + '-' + str(time.monotonic_ns()),
                               vm='vm-07', project='atrice', label=label, instructions=instructions, **arguments)
        self.assertTrue(task['ok'], task)
        self.stand.service.approve('operator', task['task_id'])
        return task

    def prompts(self, session_name, settle=1.5):
        """Сколько поручений дошло до рабочего (по экрану сессии, после паузы на отрисовку)."""
        time.sleep(settle)
        return self.stand.guest.screen(session_name).count('Модель: работаю над')


class GuestDeliveryTest(StandCase):
    def test_new_session_report_and_revision_in_same_session(self):
        task = self.approve_new()
        done = self.stand.wait_state(task['task_id'], 'completed')
        report = json.loads(done['report'])
        self.assertEqual(report['outcome'], 'done')
        session = self.stand.store.session(task['session_id'])
        folder = self.stand.guest.spool / task['task_id']
        self.assertTrue((folder / 'delivered.json').exists())
        self.assertEqual(json.loads((folder / 'delivered.json').read_text())['nonce'], done['nonce'])
        view = self.stand.call('get_task', task_id=task['task_id'])
        self.assertTrue(view['report']['untrusted'])
        self.assertTrue(view['next']['revision_allowed'])
        self.stand.dispatcher.refresh()
        revision = self.stand.call('start_task', request_id='req-revision-1', revision_of=task['task_id'],
                                   instructions='Исправь первое замечание')
        self.assertTrue(revision['ok'], revision)
        self.stand.service.approve('operator', revision['task_id'])
        self.stand.wait_state(revision['task_id'], 'completed')
        self.assertEqual(self.prompts(session['name']), 2)
        self.assertEqual(self.stand.guest.sessions(), {session['name']})
        self.assertTrue(self.stand.store.verify_audit())

    def test_busy_session_refused_by_service_and_by_guest(self):
        task = self.approve_new(instructions='[stand:slow=30] долгая работа')
        running = self.stand.wait_state(task['task_id'], 'running')
        self.assertEqual(self.stand.call('start_task', request_id='req-busy-0001', session_id=task['session_id'],
                                         instructions='ещё')['error'], 'session-busy')
        # Даже если бы сервис пропустил, гость не вставит поручение в занятую сессию.
        session = self.stand.store.session(task['session_id'])
        fake = dict(running, task_id=contract.new_task_id())
        result = self.stand.guest.executor.deliver('task-deliver', fake, session, b'x', contract.new_nonce(),
                                                   time.time() + 30)
        self.assertEqual((result.outcome, result.code), ('refused', 'session-busy'))
        self.assertFalse((self.stand.guest.spool / fake['task_id']).exists())
        self.assertEqual(self.prompts(session['name']), 1)

    def test_repeated_delivery_of_same_task_is_refused(self):
        task = self.approve_new()
        done = self.stand.wait_state(task['task_id'], 'completed')
        self.stand.dispatcher.refresh()
        session = self.stand.store.session(task['session_id'])
        result = self.stand.guest.executor.deliver('task-deliver', done, session, b'x', contract.new_nonce(),
                                                   time.time() + 30)
        self.assertEqual((result.outcome, result.code), ('refused', 'task-exists'))
        self.assertEqual(self.prompts(session['name']), 1)

    def test_ordinary_sessions_and_expired_requests_get_nothing(self):
        self.stand.guest.tmux('new-session', '-d', '-s', 'claude-0123456789abcdef', '--', 'sleep', '60')
        ordinary = {'session_id': 'vm-07:claude-0123456789abcdef', 'name': 'claude-0123456789abcdef',
                    'conversation': contract.new_conversation_id(), 'label': 'x'}
        task = {'task_id': contract.new_task_id()}
        result = self.stand.guest.executor.deliver('task-deliver', task, ordinary, b'x', contract.new_nonce(),
                                                   time.time() + 30)
        self.assertEqual((result.outcome, result.code), ('refused', 'bad-request'))
        managed = {'name': contract.new_session_name(), 'conversation': contract.new_conversation_id(),
                   'label': 'late'}
        result = self.stand.guest.executor.deliver('task-create', task, managed, b'x', contract.new_nonce(),
                                                   time.time() - 1, str(self.stand.guest.project))
        self.assertEqual((result.outcome, result.code), ('refused', 'expired'))
        self.assertEqual(self.stand.guest.sessions(), {'claude-0123456789abcdef'})
        self.assertFalse(any(self.stand.guest.spool.iterdir()))

    def test_trailing_newline_and_surrogates_are_refused_and_service_survives(self):
        managed = {'name': contract.new_session_name(), 'conversation': contract.new_conversation_id(),
                   'label': 'x'}
        result = self.stand.guest.executor.deliver('task-create', {'task_id': contract.new_task_id() + '\n'}, managed,
                                                   b'x', contract.new_nonce(), time.time() + 30,
                                                   str(self.stand.guest.project))
        self.assertEqual((result.outcome, result.code), ('refused', 'bad-request'))
        result = self.stand.guest.executor.deliver('task-create', {'task_id': contract.new_task_id()}, managed,
                                                   b'x', contract.new_nonce(), time.time() + 30,
                                                   str(self.stand.guest.project) + '/\ud800')
        self.assertEqual((result.outcome, result.code), ('refused', 'bad-request'))
        self.assertFalse(any(self.stand.guest.spool.iterdir()))
        self.assertIn('tasks', self.stand.guest.executor.ping()['features'])  # служба жива, поток в порядке

    def test_cancel_tombstone_blocks_late_delivery(self):
        managed = {'name': contract.new_session_name(), 'conversation': contract.new_conversation_id(),
                   'label': 'late'}
        task = {'task_id': contract.new_task_id()}
        reply = self.stand.guest.executor.cancel(task, managed, time.time() + 30)
        self.assertTrue(reply['ok'] and reply['tombstone'], reply)
        result = self.stand.guest.executor.deliver('task-create', task, managed, b'x', contract.new_nonce(),
                                                   time.time() + 30, str(self.stand.guest.project))
        self.assertEqual((result.outcome, result.code), ('refused', 'task-exists'))
        self.assertEqual(self.stand.guest.sessions(), set())

    def test_cancel_of_other_task_does_not_interrupt(self):
        task = self.approve_new(instructions='[stand:slow=30] долгая работа')
        self.stand.wait_state(task['task_id'], 'running')
        time.sleep(1)
        session = self.stand.store.session(task['session_id'])
        reply = self.stand.guest.executor.cancel({'task_id': contract.new_task_id()}, session, time.time() + 30)
        self.assertTrue(reply['ok'])
        self.assertFalse(reply['interrupted'])
        time.sleep(0.5)
        self.assertNotIn('Interrupted', self.stand.guest.screen(session['name']))

    def test_delivery_refused_into_split_pane_and_no_pointer_file(self):
        task = self.approve_new()
        self.stand.wait_state(task['task_id'], 'completed')
        self.assertFalse((self.stand.guest.spool / task['task_id'] / 'pointer.txt').exists())
        self.stand.dispatcher.refresh()
        session = self.stand.store.session(task['session_id'])
        self.stand.guest.tmux('split-window', '-d', '-t', '=%s:' % session['name'], 'sleep', '60')
        result = self.stand.guest.executor.deliver('task-deliver', {'task_id': contract.new_task_id()}, session,
                                                   b'x', contract.new_nonce(), time.time() + 30)
        self.assertEqual((result.outcome, result.code), ('refused', 'pane-state'))

    def test_cwd_outside_home_is_refused(self):
        managed = {'name': contract.new_session_name(), 'conversation': contract.new_conversation_id(),
                   'label': 'x'}
        result = self.stand.guest.executor.deliver('task-create', {'task_id': contract.new_task_id()}, managed,
                                                   b'x', contract.new_nonce(), time.time() + 30, '/etc')
        self.assertEqual((result.outcome, result.code), ('refused', 'bad-cwd'))
        self.assertEqual(self.stand.guest.sessions(), set())


class FailureTest(StandCase):
    def test_cancel_running_interrupts_and_blocks_session(self):
        task = self.approve_new(instructions='[stand:slow=60] долгая работа')
        self.stand.wait_state(task['task_id'], 'running')
        time.sleep(1)
        self.stand.service.cancel('operator', task['task_id'])
        self.stand.wait_state(task['task_id'], 'cancelled')
        session = self.stand.store.session(task['session_id'])
        self.assertEqual(session['status'], 'interrupted')
        self.assertIn('Interrupted', self.stand.guest.screen(session['name']))
        self.assertTrue((self.stand.guest.spool / task['task_id'] / 'cancelled.json').exists())
        self.assertEqual(self.stand.call('start_task', request_id='req-after-cancel', session_id=task['session_id'],
                                         instructions='ещё')['error'], 'session-state-unknown')

    def test_lost_reply_and_restart_reconcile_without_second_delivery(self):
        self.stand.guest.drop_reply = 1
        task = self.approve_new()
        self.stand.dispatcher.step()
        lost = self.stand.store.task(task['task_id'])
        self.assertEqual(lost['state'], 'dispatching')
        self.assertIn('не подтверждена', lost['attention'])
        # Рестарт хоста: новые сервис и исполнитель над той же базой.
        self.stand.restart_service()
        time.sleep(self.stand.dispatcher.not_after_seconds + 1.5)
        done = self.stand.wait_state(task['task_id'], 'completed')
        self.assertEqual(done['attempts'], 1)
        session = self.stand.store.session(task['session_id'])
        self.assertEqual(self.prompts(session['name']), 1)
        reasons = [row['reason'] for row in self.stand.store.timeline(task['task_id'])]
        self.assertIn('сверка: доставлено', reasons)

    def test_intent_only_marker_goes_to_operator(self):
        task = self.approve_new()
        nonce = contract.new_nonce()
        with self.stand.store.transaction() as connection:
            self.stand.store.move(connection, task['task_id'], 'approved', 'dispatching', 'test', nonce=nonce,
                                  not_after=time.time() - 10, attempts=1)
        folder = self.stand.guest.spool / task['task_id']
        folder.mkdir()
        (folder / 'dispatch.json').write_text(json.dumps({'task_id': task['task_id'], 'nonce': nonce}))
        self.stand.dispatcher.step()
        stuck = self.stand.store.task(task['task_id'])
        self.assertEqual(stuck['state'], 'needs_attention')
        self.assertEqual(self.stand.guest.sessions(), set())
        self.assertEqual(self.stand.call('get_task', task_id=task['task_id'])['state'], 'needs_attention')
        self.stand.service.resolve('operator', task['task_id'], 'fail')
        self.assertEqual(self.stand.store.task(task['task_id'])['state'], 'failed')

    def test_busy_port_sends_nothing_then_delivers(self):
        self.stand.guest.busy_port = True
        task = self.approve_new()
        self.stand.dispatcher.step()
        waiting = self.stand.store.task(task['task_id'])
        self.assertEqual(waiting['state'], 'approved')
        self.assertIn('гость недоступен', waiting['attention'])
        self.assertFalse(any(self.stand.guest.spool.iterdir()))
        self.stand.guest.busy_port = False
        self.stand.wait_state(task['task_id'], 'completed')

    def test_bad_report_waiting_input_and_deadline(self):
        task = self.approve_new(instructions='[stand:bad-report] проверь')
        self.stand.wait_state(task['task_id'], 'running')
        deadline = time.monotonic() + 15
        while 'отчёт не принят' not in (self.stand.store.task(task['task_id'])['attention'] or ''):
            self.assertLess(time.monotonic(), deadline, 'плохой отчёт не замечен')
            self.stand.dispatcher.step()
            time.sleep(0.2)
        self.assertIn('маркер', self.stand.store.task(task['task_id'])['attention'])
        with self.stand.store.transaction() as connection:
            self.stand.store.update(connection, task['task_id'], deadline_at=time.time() - 1)
        self.stand.wait_state(task['task_id'], 'timed_out')

        asking = self.approve_new('audit-b', instructions='[stand:ask] проверь')
        self.stand.wait_state(asking['task_id'], 'running')
        deadline = time.monotonic() + 15
        while 'ждёт человека' not in (self.stand.store.task(asking['task_id'])['attention'] or ''):
            self.assertLess(time.monotonic(), deadline, 'ожидание человека не замечено')
            self.stand.dispatcher.step()
            time.sleep(0.2)

    def test_session_exit_needs_attention(self):
        task = self.approve_new(instructions='[stand:exit] проверь')
        self.stand.wait_state(task['task_id'], 'needs_attention')
        self.assertEqual(self.stand.store.session(task['session_id'])['status'], 'gone')

    def test_too_large_report_is_not_taken(self):
        task = self.approve_new(instructions='[stand:no-report] [stand:slow=2] проверь')
        running = self.stand.wait_state(task['task_id'], 'running')
        (self.stand.guest.spool / task['task_id'] / 'report.json').write_bytes(b' ' * (contract.REPORT_LIMIT + 10))
        deadline = time.monotonic() + 10
        while 'отчёт не принят' not in (self.stand.store.task(task['task_id'])['attention'] or ''):
            self.assertLess(time.monotonic(), deadline)
            self.stand.dispatcher.step()
            time.sleep(0.2)
        self.assertEqual(self.stand.store.task(task['task_id'])['state'], 'running')
        self.assertTrue(running)

    def test_cancel_during_uncertain_delivery_and_attempt_limit(self):
        self.stand.guest.drop_reply = 1
        task = self.approve_new(instructions='[stand:slow=30] работа')
        self.stand.dispatcher.step()
        self.assertEqual(self.stand.store.task(task['task_id'])['state'], 'dispatching')
        self.stand.service.cancel('operator', task['task_id'])
        self.stand.wait_state(task['task_id'], 'cancelled')
        session = self.stand.store.session(task['session_id'])
        self.assertEqual(session['status'], 'interrupted')
        self.assertTrue((self.stand.guest.spool / task['task_id'] / 'cancelled.json').exists())

        self.stand.guest.busy_port = True
        stuck = self.approve_new('audit-b')
        for _ in range(4):
            self.stand.dispatcher.step()
        self.assertEqual(self.stand.store.task(stuck['task_id'])['state'], 'needs_attention')
        self.stand.service.resolve('operator', stuck['task_id'], 'fail')
        self.stand.guest.busy_port = False
        self.stand.dispatcher.refresh()  # в госте сессии нет — место больше не занято
        self.assertIn(self.stand.store.session(stuck['session_id'])['status'], ('released', 'gone'))
        self.assertEqual(self.stand.service.release_session('operator', session['session_id'])['status'],
                         'released')
        self.assertTrue(self.approve_new('audit-c')['ok'])

    def test_single_dispatcher_per_store(self):
        self.stand.dispatcher.acquire()
        try:
            with self.assertRaises(DispatcherBusy):
                self.stand.new_dispatcher().acquire()
        finally:
            self.stand.dispatcher.release()


class OwnerBindingTest(StandCase):
    """0010: ввод только в зафиксированную панель подтверждённого владельца."""

    def idle_session(self):
        task = self.approve_new()
        self.stand.wait_state(task['task_id'], 'completed')
        self.stand.dispatcher.refresh()
        return task, self.stand.store.session(task['session_id'])

    def registry_record(self, conversation):
        for path in self.stand.guest.registry.glob('*.json'):
            record = json.loads(path.read_text())
            if record.get('sessionId') == conversation:
                return path, record
        raise AssertionError('нет записи реестра')

    def deliver(self, session, task_id=None):
        task = {'task_id': task_id or contract.new_task_id()}
        return task, self.stand.guest.executor.deliver('task-deliver', task, session, b'x', contract.new_nonce(),
                                                       time.time() + 30)

    def wrap_tmux(self, before=None, after=None):
        """Сбой между проверкой и вводом: действие до или после команды tmux службы."""
        tmux = self.stand.guest.responder.TaskTmux
        original = tmux.run
        calls = []

        def tmux_run(*arguments):
            calls.append(arguments)
            if before and arguments[0] in before:
                before[arguments[0]](arguments)
            result = original(*arguments)
            if after and arguments[0] in after:
                after[arguments[0]](arguments)
            return result
        tmux.run = staticmethod(tmux_run)
        self.addCleanup(setattr, tmux, 'run', staticmethod(original))
        return calls

    def test_uuid_mismatch_refuses_without_input_and_blocks_session(self):
        task, session = self.idle_session()
        path, record = self.registry_record(session['conversation'])
        path.write_text(json.dumps(dict(record, sessionId=contract.new_conversation_id())))
        revision = self.stand.call('start_task', request_id='req-uuid-0001', session_id=session['session_id'],
                                   instructions='ещё')
        self.stand.service.approve('operator', revision['task_id'])
        stuck = self.stand.wait_state(revision['task_id'], 'needs_attention')
        self.assertIn('owner-unconfirmed', self.stand.store.timeline(stuck['task_id'])[-1]['reason'])
        self.assertIn('ввода не было', stuck['attention'])
        self.assertFalse((self.stand.guest.spool / revision['task_id']).exists())
        self.assertEqual(self.prompts(session['name']), 1)
        self.assertEqual(self.stand.store.session(session['session_id'])['status'], 'interrupted')
        self.assertEqual(self.stand.call('start_task', request_id='req-uuid-0002', session_id=session['session_id'],
                                         instructions='ещё')['error'], 'session-state-unknown')

    def test_claude_of_other_pane_is_not_owner(self):
        first, session_a = self.idle_session()
        second = self.approve_new('audit-b')
        self.stand.wait_state(second['task_id'], 'completed')
        session_b = self.stand.store.session(second['session_id'])
        # Реестр называет разговор A, но процесс — Claude из панели B.
        path_a, record_a = self.registry_record(session_a['conversation'])
        _, record_b = self.registry_record(session_b['conversation'])
        path_a.write_text(json.dumps(dict(record_b, sessionId=session_a['conversation'])))
        path_b, _ = self.registry_record(session_b['conversation'])
        path_b.unlink()
        task, result = self.deliver(session_a)
        self.assertEqual((result.outcome, result.code), ('refused', 'owner-unconfirmed'))
        self.assertIn('не принадлежит панели', result.message)
        self.assertFalse((self.stand.guest.spool / task['task_id']).exists())
        self.assertEqual((self.prompts(session_a['name']), self.prompts(session_b['name'], 0)), (1, 1))

    def test_two_live_records_for_one_conversation_are_ambiguous(self):
        _, session = self.idle_session()
        path, record = self.registry_record(session['conversation'])
        twin = subprocess.Popen(['sleep', '30'])
        self.addCleanup(twin.wait)
        self.addCleanup(twin.kill)
        with open('/proc/%d/stat' % twin.pid, 'rb') as handle:
            started = handle.read().rsplit(b')', 1)[1].split()[19].decode()
        (path.parent / ('%d.json' % twin.pid)).write_text(json.dumps(
            dict(record, pid=twin.pid, procStart=started)))
        _, result = self.deliver(session)
        self.assertEqual((result.outcome, result.code), ('refused', 'owner-unconfirmed'))

    def test_pane_respawned_between_check_and_paste(self):
        _, session = self.idle_session()
        guest = self.stand.guest
        calls = self.wrap_tmux(before={'set-buffer': lambda arguments: guest.tmux(
            'respawn-pane', '-k', '-t', '=%s:' % session['name'], 'sleep', '60')})
        task, result = self.deliver(session)
        self.assertEqual((result.outcome, result.code), ('refused', 'owner-changed'))
        self.assertFalse(result.detail.get('pasted'))
        self.assertFalse(any(call[0] in ('paste-buffer', 'send-keys') for call in calls))
        markers = self.stand.guest.spool / task['task_id']
        self.assertEqual(json.loads((markers / 'undelivered.json').read_text())['reason'], 'owner-changed')
        self.assertFalse((markers / 'delivered.json').exists())

    def test_session_replaced_under_same_name_between_check_and_paste(self):
        _, session = self.idle_session()
        guest = self.stand.guest

        def replace(arguments):
            guest.kill_session(session['name'])
            guest.tmux('new-session', '-d', '-s', session['name'], '--', 'sleep', '60')
        calls = self.wrap_tmux(before={'set-buffer': replace})
        _, result = self.deliver(session)
        self.assertEqual((result.outcome, result.code), ('refused', 'owner-changed'))
        self.assertFalse(any(call[0] in ('paste-buffer', 'send-keys') for call in calls))
        self.assertNotIn('Поручение', guest.screen(session['name']))

    def test_owner_lost_between_paste_and_enter_sends_no_enter(self):
        _, session = self.idle_session()
        path, record = self.registry_record(session['conversation'])
        calls = self.wrap_tmux(after={'paste-buffer': lambda arguments: path.write_text(
            json.dumps(dict(record, sessionId=contract.new_conversation_id())))})
        task, result = self.deliver(session)
        self.assertEqual((result.outcome, result.code), ('refused', 'owner-changed'))
        self.assertTrue(result.detail.get('pasted'))
        self.assertFalse(any(call[0] == 'send-keys' for call in calls))
        self.assertEqual(self.prompts(session['name']), 1)
        markers = self.stand.guest.spool / task['task_id']
        self.assertEqual(json.loads((markers / 'pasted.json').read_text())['reason'], 'owner-unconfirmed')
        self.assertFalse((markers / 'undelivered.json').exists())
        # Ссылка в строке ввода: сессия не выглядит свободной.
        hook = self.stand.guest.responder.HookStates.read(session['conversation'])
        self.assertEqual((hook['state'], hook['task']), ('busy', task['task_id']))

    def test_copy_mode_is_transient_and_does_not_block_session(self):
        _, session = self.idle_session()
        guest = self.stand.guest
        guest.tmux('copy-mode', '-t', '=%s:' % session['name'])
        revision = self.stand.call('start_task', request_id='req-copy-mode', session_id=session['session_id'],
                                   instructions='ещё')
        self.stand.service.approve('operator', revision['task_id'])
        self.stand.dispatcher.step()
        waiting = self.stand.store.task(revision['task_id'])
        self.assertEqual(waiting['state'], 'approved')
        self.assertIn('панель занята', waiting['attention'])
        self.assertFalse((guest.spool / revision['task_id']).exists())
        self.assertEqual(self.stand.store.session(session['session_id'])['status'], 'live')
        for _ in range(5):  # долгая прокрутка не расходует попытки доставки
            self.stand.dispatcher.step()
        waiting = self.stand.store.task(revision['task_id'])
        self.assertEqual((waiting['state'], waiting['attempts']), ('approved', 0))
        guest.tmux('send-keys', '-t', '=%s:' % session['name'], '-X', 'cancel')
        self.stand.wait_state(revision['task_id'], 'completed')
        self.assertEqual(self.prompts(session['name']), 2)

    def test_split_after_folder_goes_to_operator_without_blocking_session(self):
        _, session = self.idle_session()
        guest = self.stand.guest
        self.wrap_tmux(before={'set-buffer': lambda arguments: guest.tmux(
            'split-window', '-d', '-t', '=%s:' % session['name'], 'sleep', '60')})
        revision = self.stand.call('start_task', request_id='req-split-late', session_id=session['session_id'],
                                   instructions='ещё')
        self.stand.service.approve('operator', revision['task_id'])
        stuck = self.stand.wait_state(revision['task_id'], 'needs_attention')
        self.assertIn('не доставлено', stuck['attention'])
        self.assertEqual(self.stand.store.session(session['session_id'])['status'], 'live')
        self.assertEqual(json.loads((guest.spool / revision['task_id'] / 'undelivered.json').read_text())['reason'],
                         'pane-state')

    def test_tmux_failure_on_recheck_does_not_block_session(self):
        _, session = self.idle_session()
        tmux = self.stand.guest.responder.TaskTmux
        original = tmux.panes
        calls = []

        def task_panes(target):
            calls.append(target)
            return None if target.startswith('%') else original(target)
        tmux.panes = staticmethod(task_panes)
        self.addCleanup(setattr, tmux, 'panes', staticmethod(original))
        revision = self.stand.call('start_task', request_id='req-tmux-recheck', session_id=session['session_id'],
                                   instructions='ещё')
        self.stand.service.approve('operator', revision['task_id'])
        stuck = self.stand.wait_state(revision['task_id'], 'needs_attention')
        self.assertIn('не доставлено', stuck['attention'])
        self.assertEqual(self.stand.store.session(session['session_id'])['status'], 'live')
        self.assertEqual(self.prompts(session['name']), 1)

    def test_input_goes_to_fixed_pane_id(self):
        _, session = self.idle_session()
        calls = self.wrap_tmux()
        _, result = self.deliver(session)
        self.assertEqual(result.outcome, 'delivered', result)
        targets = {call[call.index('-t') + 1] for call in calls if call[0] in ('paste-buffer', 'send-keys')}
        self.assertEqual(len(targets), 1)
        self.assertRegex(targets.pop(), r'^%[0-9]+$')

    def test_background_claude_is_not_owner(self):
        guest = self.stand.guest
        name, conversation = contract.new_session_name(), contract.new_conversation_id()
        fake = guest.root / 'background_claude.py'
        fake.write_text(
            'import json, os, sys, time\n'
            'started = open("/proc/self/stat", "rb").read().rsplit(b")", 1)[1].split()[19].decode()\n'
            'path = os.path.join(%r, "%%d.json" %% os.getpid())\n'
            'open(path, "w").write(json.dumps({"pid": os.getpid(), "sessionId": %r, "procStart": started}))\n'
            'time.sleep(60)\n' % (str(guest.registry), conversation))
        guest.tmux('new-session', '-d', '-s', name, '--', 'sh', '-c',
                   'set -m; %s -I %s & wait' % (sys.executable, fake))
        deadline = time.monotonic() + 5
        while not any(json.loads(path.read_text()).get('sessionId') == conversation
                      for path in guest.registry.glob('*.json')):
            self.assertLess(time.monotonic(), deadline)
            time.sleep(0.1)
        (guest.state / (conversation + '.json')).write_text(json.dumps({'state': 'idle', 'event': 'Stop'}))
        task, result = self.deliver({'name': name, 'conversation': conversation})
        self.assertEqual((result.outcome, result.code), ('refused', 'owner-unconfirmed'))
        self.assertIn('переднем плане', result.message)
        self.assertFalse((guest.spool / task['task_id']).exists())


class CancelAndHookTest(StandCase):
    """0010: отмена на запросе разрешения, простой без отчёта, безопасный повтор отмены."""

    def escapes(self):
        tmux = self.stand.guest.responder.TaskTmux
        original = tmux.run
        sent = []

        def tmux_run(*arguments):
            if arguments[0] == 'send-keys' and arguments[-1] == 'Escape':
                sent.append(arguments)
            return original(*arguments)
        tmux.run = staticmethod(tmux_run)
        self.addCleanup(setattr, tmux, 'run', staticmethod(original))
        return sent

    def wait_attention(self, task_id, text, seconds=15):
        deadline = time.monotonic() + seconds
        while text not in (self.stand.store.task(task_id)['attention'] or ''):
            self.assertLess(time.monotonic(), deadline, 'не дождались отметки «%s»' % text)
            self.stand.dispatcher.step()
            time.sleep(0.2)

    def test_cancel_while_waiting_for_permission_interrupts(self):
        task = self.approve_new(instructions='[stand:ask] проверь')
        self.stand.wait_state(task['task_id'], 'running')
        self.wait_attention(task['task_id'], 'ждёт человека')
        session = self.stand.store.session(task['session_id'])
        hook = self.stand.guest.responder.HookStates.read(session['conversation'])
        self.assertEqual((hook['state'], hook['task']), ('needs_input', task['task_id']))
        sent = self.escapes()
        self.stand.service.cancel('operator', task['task_id'])
        self.stand.wait_state(task['task_id'], 'cancelled')
        self.assertEqual(len(sent), 1)
        self.assertIn('Interrupted', self.stand.guest.screen(session['name']))
        self.assertEqual(self.stand.store.session(task['session_id'])['status'], 'interrupted')

    def test_idle_without_report_is_noticed(self):
        task = self.approve_new(instructions='[stand:no-report] проверь')
        self.stand.wait_state(task['task_id'], 'running')
        self.wait_attention(task['task_id'], 'отчёта нет')
        session = self.stand.store.session(task['session_id'])
        hook = self.stand.guest.responder.HookStates.read(session['conversation'])
        self.assertEqual((hook['state'], hook['task']), ('idle', task['task_id']))
        self.assertEqual(self.stand.store.task(task['task_id'])['state'], 'running')

    def test_cancel_retry_after_lost_reply_sends_escape_once(self):
        task = self.approve_new(instructions='[stand:slow=60] долгая работа')
        self.stand.wait_state(task['task_id'], 'running')
        time.sleep(1)
        sent = self.escapes()
        self.stand.service.cancel('operator', task['task_id'])
        self.stand.guest.drop_reply = 1
        self.stand.dispatcher.step()
        lost = self.stand.store.task(task['task_id'])
        self.assertEqual(lost['state'], 'cancelling')
        self.assertIn('отмена ждёт гостя', lost['attention'])
        time.sleep(0.5)
        session = self.stand.store.session(task['session_id'])
        reply = self.stand.guest.executor.cancel(task, session, time.time() + 30)
        self.assertEqual((reply['repeat'], reply['outcome'], reply['escape'], reply['marked']),
                         (True, 'recorded', 'sent', False))
        self.stand.wait_state(task['task_id'], 'cancelled')
        self.assertEqual(len(sent), 1)
        self.assertEqual(self.stand.store.session(task['session_id'])['status'], 'interrupted')

    def test_cancel_with_intent_but_no_outcome_goes_to_operator(self):
        task = self.approve_new(instructions='[stand:slow=60] долгая работа')
        self.stand.wait_state(task['task_id'], 'running')
        time.sleep(1)
        # Как после сбоя службы между намерением и записью исхода.
        (self.stand.guest.spool / task['task_id'] / 'cancel-intent.json').write_text(
            json.dumps({'task_id': task['task_id']}))
        sent = self.escapes()
        self.stand.service.cancel('operator', task['task_id'])
        stuck = self.stand.wait_state(task['task_id'], 'needs_attention')
        self.assertIn('исход Escape неизвестен', self.stand.store.timeline(stuck['task_id'])[-1]['reason'])
        self.assertEqual(sent, [])
        self.assertEqual(self.stand.store.session(task['session_id'])['status'], 'interrupted')
        self.assertNotIn('Interrupted', self.stand.guest.screen(self.stand.store.session(task['session_id'])['name']))
        self.stand.service.resolve('operator', task['task_id'], 'fail')
        self.assertEqual(self.stand.store.task(task['task_id'])['state'], 'failed')

    def test_cancel_in_copy_mode_waits_and_retries_once(self):
        task = self.approve_new(instructions='[stand:slow=60] долгая работа')
        self.stand.wait_state(task['task_id'], 'running')
        time.sleep(1)
        session = self.stand.store.session(task['session_id'])
        self.stand.guest.tmux('copy-mode', '-t', '=%s:' % session['name'])
        sent = self.escapes()
        self.stand.service.cancel('operator', task['task_id'])
        self.stand.dispatcher.step()
        waiting = self.stand.store.task(task['task_id'])
        self.assertEqual(waiting['state'], 'cancelling')
        self.assertIn('отмена ждёт панель', waiting['attention'])
        self.assertEqual(sent, [])
        self.stand.guest.tmux('send-keys', '-t', '=%s:' % session['name'], '-X', 'cancel')
        self.stand.wait_state(task['task_id'], 'cancelled')
        self.assertEqual(len(sent), 1)
        self.assertIn('Interrupted', self.stand.guest.screen(session['name']))

    def test_cancel_refuses_escape_when_owner_unconfirmed(self):
        task = self.approve_new(instructions='[stand:slow=60] долгая работа')
        self.stand.wait_state(task['task_id'], 'running')
        time.sleep(1)
        session = self.stand.store.session(task['session_id'])
        for path in self.stand.guest.registry.glob('*.json'):
            if json.loads(path.read_text()).get('sessionId') == session['conversation']:
                path.unlink()
        sent = self.escapes()
        self.stand.service.cancel('operator', task['task_id'])
        stuck = self.stand.wait_state(task['task_id'], 'needs_attention')
        self.assertIn('Escape не отправлен (refused)', self.stand.store.timeline(stuck['task_id'])[-1]['reason'])
        self.assertEqual(sent, [])
        self.assertEqual(self.stand.store.session(task['session_id'])['status'], 'interrupted')


class CreateRaceTest(StandCase):
    def test_mark_busy_after_prompt_and_stop_of_new_session_keeps_hook_state(self):
        """UserPromptSubmit и даже Stop новой сессии пришли раньше mark_busy службы:
        отметка их не затирает и pending не ставит."""
        responder, guest = self.stand.guest.responder, self.stand.guest
        conversation, task_id = contract.new_conversation_id(), contract.new_task_id()

        def hook(**payload):
            subprocess.run([sys.executable, '-I', str(V2 / 'task-hook.py')],
                           input=json.dumps(dict(payload, session_id=conversation)).encode(),
                           env=dict(os.environ, AGENT_DOCKER_TASK_STATE=str(guest.state)), check=True, timeout=10)
        hook(hook_event_name='SessionStart')
        hook(hook_event_name='UserPromptSubmit', prompt='Поручение %s.' % task_id)
        responder.HookStates.mark_busy(conversation, task_id, pending=False)
        hook(hook_event_name='Stop')
        state = responder.HookStates.read(conversation)
        self.assertEqual((state['state'], state['task']), ('idle', task_id))
        self.assertNotIn('pending', state)
        responder.HookStates.mark_busy(conversation, task_id, pending=False)
        self.assertEqual(responder.HookStates.read(conversation)['state'], 'idle')
        # Отметка до первого события — busy без pending: Stop её снимает.
        other = contract.new_conversation_id()
        responder.HookStates.mark_busy(other, task_id, pending=False)
        conversation = other
        hook(hook_event_name='Stop')
        self.assertEqual(responder.HookStates.read(other)['state'], 'idle')

    def test_mark_busy_waits_for_hook_lock_and_keeps_newer_event(self):
        """Служба читает и пишет состояние только под .lock: событие хука, записанное,
        пока она ждала, не затирается (без flock mark_busy записал бы delivered сразу)."""
        import fcntl
        import threading
        responder, guest = self.stand.guest.responder, self.stand.guest
        conversation, task_id = contract.new_conversation_id(), contract.new_task_id()
        path = guest.state / (conversation + '.json')
        lock = os.open(str(guest.state / '.lock'), os.O_RDWR | os.O_CREAT, 0o660)
        try:
            fcntl.flock(lock, fcntl.LOCK_EX)
            worker = threading.Thread(target=responder.HookStates.mark_busy, args=(conversation, task_id))
            worker.start()
            time.sleep(0.5)
            self.assertTrue(worker.is_alive(), 'mark_busy не ждёт блокировку')
            self.assertFalse(path.exists())
            path.write_text(json.dumps({'state': 'busy', 'event': 'UserPromptSubmit', 'task': task_id}))
        finally:
            fcntl.flock(lock, fcntl.LOCK_UN)
            os.close(lock)
        worker.join(5)
        self.assertEqual(json.loads(path.read_text())['event'], 'UserPromptSubmit')

    def test_restore_does_not_override_newer_hook_event(self):
        responder = self.stand.guest.responder
        conversation, task_id = contract.new_conversation_id(), contract.new_task_id()
        previous = {'state': 'idle', 'event': 'Stop'}
        responder.HookStates.mark_busy(conversation, task_id)
        (self.stand.guest.state / (conversation + '.json')).write_text(json.dumps(
            {'state': 'busy', 'event': 'UserPromptSubmit', 'task': task_id}))
        responder.HookStates.restore(conversation, task_id, previous)
        self.assertEqual(responder.HookStates.read(conversation)['state'], 'busy')
        fresh = contract.new_conversation_id()
        responder.HookStates.mark_busy(fresh, task_id)
        responder.HookStates.restore(fresh, task_id, previous)
        self.assertEqual(responder.HookStates.read(fresh)['state'], 'idle')


class UndeliveredTest(StandCase):
    """0010: подтверждённый undelivered не возвращается в approved: тот же task_id гость не примет."""

    def test_confirmed_undelivered_goes_to_operator_not_to_retry(self):
        first = self.approve_new()
        self.stand.wait_state(first['task_id'], 'completed')
        self.stand.dispatcher.refresh()
        session = self.stand.store.session(first['session_id'])
        task = self.stand.call('start_task', request_id='req-undelivered', session_id=session['session_id'],
                               instructions='ещё')
        self.stand.service.approve('operator', task['task_id'])
        nonce = contract.new_nonce()
        with self.stand.store.transaction() as connection:
            self.stand.store.move(connection, task['task_id'], 'approved', 'dispatching', 'test', nonce=nonce,
                                  not_after=time.time() - 10, attempts=1)
        folder = self.stand.guest.spool / task['task_id']
        folder.mkdir()
        for name in ('dispatch', 'undelivered'):
            (folder / (name + '.json')).write_text(json.dumps({'task_id': task['task_id'], 'nonce': nonce}))
        # Регрессия: прежний автоповтор с новым nonce гость отверг бы как task-exists.
        retry = self.stand.guest.executor.deliver('task-deliver', self.stand.store.task(task['task_id']), session,
                                                  b'x', contract.new_nonce(), time.time() + 30)
        self.assertEqual((retry.outcome, retry.code), ('refused', 'task-exists'))
        self.stand.dispatcher.step()
        stuck = self.stand.store.task(task['task_id'])
        self.assertEqual(stuck['state'], 'needs_attention')
        self.assertIn('не доставлено (подтверждено гостем)', stuck['attention'])
        self.assertEqual(stuck['attempts'], 1)
        self.assertEqual(self.stand.call('get_task', task_id=task['task_id'])['state'], 'needs_attention')
        self.stand.dispatcher.step()
        self.assertEqual(self.stand.store.task(task['task_id'])['attempts'], 1)
        self.assertEqual(self.prompts(session['name']), 1)

    def test_missing_folder_after_expiry_still_retries(self):
        task = self.approve_new()
        with self.stand.store.transaction() as connection:
            self.stand.store.move(connection, task['task_id'], 'approved', 'dispatching', 'test',
                                  nonce=contract.new_nonce(), not_after=time.time() - 10, attempts=1)
        done = self.stand.wait_state(task['task_id'], 'completed')
        self.assertEqual(done['attempts'], 2)


class ReviewFindingsTest(ServiceCase):
    """Находки ревью: общий ВМ у двух принципалов, устойчивость исполнителя."""

    def setUp(self):
        super().setUp()
        shared = {'vms': {'vm-07': {'projects': {'atrice': '/home/agent/atrice'}, 'max_sessions': 1}}}
        self.service = TaskService(self.store, Principals({'principals': {'alpha': shared, 'beta': shared}}))

    def test_shared_vm_principals_do_not_see_or_block_each_other(self):
        first = self.start(principal='alpha', vm='vm-07', project='atrice', label='audit-a')
        self.assertTrue(first['ok'], first)
        self.assertEqual(self.service.call('beta', 'list_sessions', {})['sessions'], [])
        self.assertEqual(self.start(principal='beta', session_id=first['session_id'])['error'], 'unknown-session')
        second = self.start(principal='beta', vm='vm-07', project='atrice', label='audit-a')
        self.assertTrue(second['ok'], second)

    def test_dispatcher_survives_executor_errors(self):
        class Exploding(RecordingExecutor):
            def deliver(self, *arguments, **options):
                raise ConnectionRefusedError('гость лежит')

            def status(self, task, session):
                raise ConnectionRefusedError('гость лежит')

        first = self.start(principal='alpha', vm='vm-07', project='atrice', label='audit-a')
        second = self.start(principal='beta', vm='vm-07', project='atrice', label='audit-b')
        for task in (first, second):
            self.service.approve('operator', task['task_id'])
        dispatcher = Dispatcher(self.store, self.service.principals, Exploding(), contract.ReportValidator(),
                                reconcile_margin=0, not_after_seconds=0, refresh_seconds=0)
        dispatcher.step()
        dispatcher.step()
        for task in (first, second):
            stored = self.store.task(task['task_id'])
            self.assertEqual(stored['state'], 'dispatching')  # не вслепую назад в approved
            self.assertIn('сбой исполнителя', stored['attention'] or '')
        self.assertTrue(self.store.verify_audit())

    def test_reconcile_ignores_error_replies(self):
        class Failing(RecordingExecutor):
            def status(self, task, session):
                return {'ok': False, 'error': 'io', 'definite': False}, b''

        task = self.start(principal='alpha', vm='vm-07', project='atrice', label='audit-a')
        self.service.approve('operator', task['task_id'])
        with self.store.transaction() as connection:
            self.store.move(connection, task['task_id'], 'approved', 'dispatching', 'test',
                            nonce=contract.new_nonce(), not_after=time.time() - 300, attempts=1)
        Dispatcher(self.store, self.service.principals, Failing(), contract.ReportValidator(),
                   refresh_seconds=10 ** 6).step()
        stored = self.store.task(task['task_id'])
        self.assertEqual(stored['state'], 'dispatching')
        self.assertIn('ошибкой io', stored['attention'])

    def test_get_task_wait_returns_on_change(self):
        import threading
        task = self.start(principal='alpha', vm='vm-07', project='atrice', label='audit-a')
        timer = threading.Timer(0.6, self.service.approve, ('operator', task['task_id']))
        timer.start()
        started = time.monotonic()
        result = self.service.call('alpha', 'get_task', {'task_id': task['task_id'], 'wait_seconds': 10})
        self.assertEqual(result['state'], 'approved')
        self.assertLess(time.monotonic() - started, 5)


@unittest.skipUnless(HAS_TMUX, 'нужен tmux')
class LegacyGuestTest(ServiceCase):
    def test_cancel_reply_of_guest_before_0010_is_understood(self):
        class LegacyGuest(RecordingExecutor):
            def cancel(self, task, session, not_after):
                return {'ok': True, 'marked': True, 'interrupted': True, 'tombstone': False, 'alive': True,
                        'hook': {'state': 'busy', 'task': task['task_id']}}
        task = self.new_session()
        self.service.approve('operator', task['task_id'])
        with self.store.transaction() as connection:
            self.store.move(connection, task['task_id'], 'approved', 'running', 'test', nonce=contract.new_nonce())
            self.store.update_session(connection, task['session_id'], status='live')
        self.service.cancel('operator', task['task_id'])
        Dispatcher(self.store, principals(), LegacyGuest(), contract.ReportValidator()).cancel()
        self.assertEqual(self.store.task(task['task_id'])['state'], 'cancelled')
        self.assertEqual(self.store.session(task['session_id'])['status'], 'interrupted')


class EndToEndTest(unittest.TestCase):
    def test_qwen_loop_on_stand_tools_and_schema_modes(self):
        from taskd.stand import demo
        for mode in ('tools', 'no-tools'):
            summary = demo(mode=mode)
            self.assertTrue(summary['ok'], (mode, summary))
            self.assertFalse(summary['secret_in_audit'])


class ProbeTest(unittest.TestCase):
    def test_flag_report_on_stand_claude(self):
        root = Path(tempfile.mkdtemp(prefix='taskd-probe-'))
        try:
            claude = root / 'claude'
            claude.write_text('#!/bin/sh\nif [ "$1" = --version ]; then echo "0.0 (stand)"; exit 0; fi\n'
                              'exec %s -I %s "$@"\n' % (sys.executable, V2 / 'taskd' / 'stand_worker.py'))
            claude.chmod(0o755)
            report = FlagReport(str(claude)).collect()
            self.assertTrue(report['ok'], report)
        finally:
            shutil.rmtree(root, ignore_errors=True)


class HookScriptTest(unittest.TestCase):
    def run_hook(self, state, payload):
        subprocess.run([sys.executable, '-I', str(V2 / 'task-hook.py')], input=json.dumps(payload).encode(),
                       env=dict(os.environ, AGENT_DOCKER_TASK_STATE=str(state)), check=True, timeout=10)

    def test_states_and_no_prompt_text(self):
        state = Path(tempfile.mkdtemp(prefix='taskd-hook-'))
        try:
            session = contract.new_conversation_id()
            task_id = contract.new_task_id()
            path = state / (session + '.json')
            for payload, expected in (
                    ({'hook_event_name': 'SessionStart'}, 'starting'),
                    ({'hook_event_name': 'UserPromptSubmit', 'prompt': 'Поручение %s. секрет' % task_id}, 'busy'),
                    ({'hook_event_name': 'Notification', 'notification_type': 'agent_needs_input'}, 'needs_input'),
                    ({'hook_event_name': 'Stop'}, 'idle'),
                    ({'hook_event_name': 'SessionEnd'}, 'ended')):
                self.run_hook(state, dict(payload, session_id=session))
                entry = json.loads(path.read_text())
                self.assertEqual(entry['state'], expected)
            self.run_hook(state, {'hook_event_name': 'UserPromptSubmit', 'session_id': session,
                                  'prompt': 'Поручение %s. секрет' % task_id})
            entry = json.loads(path.read_text())
            self.assertEqual(entry['task'], task_id)
            self.assertNotIn('секрет', path.read_text())
            self.run_hook(state, {'hook_event_name': 'Stop', 'session_id': '../../etc/passwd'})
            self.assertEqual(sorted(item.name for item in state.iterdir() if item.name != '.lock'),
                             [session + '.json'])
        finally:
            shutil.rmtree(state, ignore_errors=True)

    def entry(self, state, session):
        return json.loads((state / (session + '.json')).read_text())

    def test_task_survives_stop_and_notification_and_is_not_carried_over(self):
        """0010: Stop и Notification не теряют task; новая задача — только из ссылки."""
        state = Path(tempfile.mkdtemp(prefix='taskd-hook-'))
        try:
            session = contract.new_conversation_id()
            first, second = contract.new_task_id(), contract.new_task_id()
            hook = lambda **payload: self.run_hook(state, dict(payload, session_id=session))  # noqa: E731
            hook(hook_event_name='SessionStart')
            hook(hook_event_name='UserPromptSubmit', prompt='Поручение %s.' % first)
            hook(hook_event_name='Notification', notification_type='agent_needs_input')
            self.assertEqual((self.entry(state, session)['state'], self.entry(state, session)['task']),
                             ('needs_input', first))
            hook(hook_event_name='Stop')
            self.assertEqual((self.entry(state, session)['state'], self.entry(state, session)['task']),
                             ('idle', first))
            hook(hook_event_name='Notification', notification_type='idle_prompt')
            self.assertEqual(self.entry(state, session)['task'], first)
            # Промпт человека без ссылки — ход не по задаче: task снимается, и
            # отмена first не прервёт его Escape-ом; ссылка задаёт задачу заново.
            hook(hook_event_name='UserPromptSubmit', prompt='ответь коротко')
            entry = self.entry(state, session)
            self.assertEqual((entry['state'], entry.get('task'), entry['foreign']), ('busy', None, True))
            hook(hook_event_name='Stop')
            self.assertNotIn('task', self.entry(state, session))
            hook(hook_event_name='UserPromptSubmit', prompt='Поручение %s.' % second)
            self.assertEqual(self.entry(state, session)['task'], second)
            # Чужая сессия не получает задачу этой.
            other = contract.new_conversation_id()
            self.run_hook(state, {'hook_event_name': 'Stop', 'session_id': other})
            self.assertNotIn('task', self.entry(state, other))
        finally:
            shutil.rmtree(state, ignore_errors=True)

    def test_pending_delivery_ignores_stale_stop_and_idle_prompt(self):
        state = Path(tempfile.mkdtemp(prefix='taskd-hook-'))
        try:
            session = contract.new_conversation_id()
            old, new = contract.new_task_id(), contract.new_task_id()
            (state / (session + '.json')).write_text(json.dumps(
                {'state': 'busy', 'event': 'delivered', 'task': new, 'pending': True}))
            for payload in ({'hook_event_name': 'Stop'},
                            {'hook_event_name': 'Notification', 'notification_type': 'idle_prompt'}):
                self.run_hook(state, dict(payload, session_id=session))
                entry = self.entry(state, session)
                self.assertEqual((entry['state'], entry['task'], entry['pending']), ('busy', new, True))
            self.run_hook(state, {'hook_event_name': 'UserPromptSubmit', 'session_id': session,
                                  'prompt': 'Поручение %s.' % new})
            entry = self.entry(state, session)
            self.assertEqual((entry['state'], entry['task']), ('busy', new))
            self.assertNotIn('pending', entry)
            self.run_hook(state, {'hook_event_name': 'Stop', 'session_id': session})
            self.assertEqual(self.entry(state, session)['state'], 'idle')
            self.assertNotEqual(self.entry(state, session)['task'], old)
        finally:
            shutil.rmtree(state, ignore_errors=True)

    def test_concurrent_events_keep_task_and_valid_state(self):
        state = Path(tempfile.mkdtemp(prefix='taskd-hook-'))
        try:
            session = contract.new_conversation_id()
            task_id = contract.new_task_id()
            self.run_hook(state, {'hook_event_name': 'UserPromptSubmit', 'session_id': session,
                                  'prompt': 'Поручение %s.' % task_id})
            processes = []
            for index in range(24):
                payload = {'hook_event_name': 'Stop'} if index % 2 else \
                    {'hook_event_name': 'Notification', 'notification_type': 'agent_needs_input'}
                process = subprocess.Popen([sys.executable, '-I', str(V2 / 'task-hook.py')], stdin=subprocess.PIPE,
                                           env=dict(os.environ, AGENT_DOCKER_TASK_STATE=str(state)))
                process.stdin.write(json.dumps(dict(payload, session_id=session)).encode())
                process.stdin.close()
                processes.append(process)
            for process in processes:
                self.assertEqual(process.wait(10), 0)
            self.assertEqual(self.entry(state, session)['task'], task_id)
            self.assertEqual(sorted(item.name for item in state.iterdir()), ['.lock', session + '.json'])
        finally:
            shutil.rmtree(state, ignore_errors=True)

    def test_hook_waits_for_lock_and_reads_state_written_meanwhile(self):
        """Хук читает прежнее состояние только под .lock: запись службы между его
        чтением и записью не теряется (без flock хук записал бы idle с task A)."""
        import fcntl
        state = Path(tempfile.mkdtemp(prefix='taskd-hook-'))
        try:
            session = contract.new_conversation_id()
            old, new = contract.new_task_id(), contract.new_task_id()
            path = state / (session + '.json')
            path.write_text(json.dumps({'state': 'busy', 'event': 'UserPromptSubmit', 'task': old}))
            lock = os.open(str(state / '.lock'), os.O_RDWR | os.O_CREAT, 0o660)
            try:
                fcntl.flock(lock, fcntl.LOCK_EX)
                process = subprocess.Popen([sys.executable, '-I', str(V2 / 'task-hook.py')], stdin=subprocess.PIPE,
                                           env=dict(os.environ, AGENT_DOCKER_TASK_STATE=str(state)))
                process.stdin.write(json.dumps({'hook_event_name': 'Stop', 'session_id': session}).encode())
                process.stdin.close()
                time.sleep(0.8)
                self.assertIsNone(process.poll(), 'хук не ждёт блокировку')
                self.assertEqual(json.loads(path.read_text())['task'], old)
                # Как mark_busy службы под той же блокировкой.
                path.write_text(json.dumps({'state': 'busy', 'event': 'delivered', 'task': new, 'pending': True}))
            finally:
                fcntl.flock(lock, fcntl.LOCK_UN)
                os.close(lock)
            self.assertEqual(process.wait(10), 0)
            entry = json.loads(path.read_text())
            self.assertEqual((entry['state'], entry['task'], entry['pending']), ('busy', new, True))
        finally:
            shutil.rmtree(state, ignore_errors=True)


class EntryPointsTest(unittest.TestCase):
    """Точки запуска после переноса логики в классы: те же команды, тот же результат."""

    def run_module(self, *arguments, stdin=b''):
        return subprocess.run([sys.executable, *arguments], input=stdin, capture_output=True, timeout=60,
                              cwd=str(V2), env=dict(os.environ, V2_STATE_DIR=tempfile.mkdtemp(prefix='taskd-entry-')))

    def test_module_commands_answer_help(self):
        for module in ('taskd.chat_bridge', 'taskd.dispatcher', 'taskd.loop', 'taskd.operator_cli',
                       'taskd.claude_probe', 'taskd.stand', 'pilot.run_pilot'):
            if module == 'taskd.chat_bridge':
                result = self.run_module('-E', '-s', '-m', module, stdin=b'{"id": 7, "op": "grants"}\n')
                reply = json.loads(result.stdout)
                self.assertEqual((result.returncode, reply['id'], reply['ok'], reply['grants']), (0, 7, True, []))
                continue
            result = self.run_module('-m', module, '--help')
            self.assertEqual(result.returncode, 0, (module, result.stderr[-300:]))

    def test_scripts_by_path(self):
        self.assertIn(b'--session-id', self.run_module('-I', str(V2 / 'taskd' / 'stand_worker.py'), '--help').stdout)
        state = Path(tempfile.mkdtemp(prefix='taskd-hook-'))
        try:
            session = contract.new_conversation_id()
            result = subprocess.run([sys.executable, '-I', str(V2 / 'task-hook.py')], timeout=10,
                                    input=json.dumps({'hook_event_name': 'Stop', 'session_id': session}).encode(),
                                    env=dict(os.environ, AGENT_DOCKER_TASK_STATE=str(state)))
            self.assertEqual(result.returncode, 0)
            self.assertEqual(json.loads((state / (session + '.json')).read_text())['state'], 'idle')
        finally:
            shutil.rmtree(state, ignore_errors=True)

    def test_compatibility_names(self):
        from pilot import run_pilot
        from taskd import chat_bridge, stand
        self.assertIs(run_pilot.main, run_pilot.PilotCommand.run)
        self.assertIs(chat_bridge.serve, chat_bridge.BridgeProcess.serve)
        self.assertIs(stand.demo, stand.StandCommand.demo)
        self.assertTrue(callable(contract.new_task_id) and contract.TASK_ID.match(contract.new_task_id()))


class ValidatorInjectionTest(ServiceCase):
    """Исполнитель проверяет отчёты валидатором, который ему передали, а не создаёт свой."""

    def test_dispatcher_uses_given_validator(self):
        class Rejecting(contract.ReportValidator):
            def validate(self, data, task_id, nonce):
                raise contract.ReportProblem('schema', 'отклонено валидатором теста')

        class Reporting(RecordingExecutor):
            def status(self, task, session):
                return {'ok': True, 'alive': True, 'hook': {'state': 'idle', 'task': task['task_id']}}, b'{}'

        task = self.new_session()
        self.service.approve('operator', task['task_id'])
        with self.store.transaction() as connection:
            self.store.move(connection, task['task_id'], 'approved', 'running', 'test', nonce=contract.new_nonce())
        validator = Rejecting()
        dispatcher = Dispatcher(self.store, principals(), Reporting(), validator, refresh_seconds=10 ** 6)
        self.assertIs(dispatcher.validator, validator)
        dispatcher.poll()
        self.assertIn('отклонено валидатором теста', self.store.task(task['task_id'])['attention'])
        with self.assertRaises(TypeError):
            Dispatcher(self.store, principals(), Reporting())


class LayeringTest(unittest.TestCase):
    """Замечания ревью 0.1.2: SQL только в TaskStore; в новых модулях — классы, импорты наверху."""

    ZONE = sorted(str(path.relative_to(V2)) for path in (V2 / 'taskd').glob('*.py')) + \
        sorted(str(path.relative_to(V2)) for path in (V2 / 'pilot').glob('*.py')) + ['task-hook.py']

    @staticmethod
    def tree(name):
        return ast.parse((V2 / name).read_text(encoding='utf-8'))

    def test_sql_lives_only_in_store(self):
        statement = re.compile(r'^\s*(SELECT|INSERT|UPDATE|DELETE)\s', re.IGNORECASE)
        for name in self.ZONE:
            if name in ('taskd/store.py',) or not name.startswith('taskd/'):
                continue
            for node in ast.walk(self.tree(name)):
                if isinstance(node, ast.Constant) and isinstance(node.value, str):
                    self.assertFalse(statement.match(node.value), '%s:%d: SQL вне TaskStore' % (name, node.lineno))
                if isinstance(node, ast.Attribute) and node.attr == 'execute' and \
                        isinstance(node.value, ast.Name) and node.value.id == 'connection':
                    self.fail('%s:%d: connection.execute вне TaskStore' % (name, node.lineno))

    def test_no_top_level_functions_or_imports_inside_functions(self):
        for name in self.ZONE:
            tree = self.tree(name)
            functions = [node.name for node in tree.body if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))]
            self.assertEqual(functions, [], name)
            for node in ast.walk(tree):
                if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    inner = [child.lineno for child in ast.walk(node)
                             if isinstance(child, (ast.Import, ast.ImportFrom))]
                    self.assertEqual(inner, [], '%s: импорт внутри %s' % (name, node.name))


class SubmitCase(ServiceCase):
    """submit_task: API без модели, сессию выбирает сервис."""

    def submit(self, principal: str = PRINCIPAL, service: TaskService | None = None,
               **arguments: Any) -> dict[str, Any]:
        arguments.setdefault('request_id', f'submit-{time.monotonic_ns()}')
        arguments.setdefault('vm', 'vm-07')
        arguments.setdefault('project', 'atrice')
        arguments.setdefault('label', 'audit-a')
        arguments.setdefault('instructions', 'Проверь модуль')
        return (service or self.service).submit(principal, arguments)

    def count(self, table: str) -> int:
        queries = {
            'requests': 'SELECT COUNT(*) AS n FROM requests',
            'tasks': 'SELECT COUNT(*) AS n FROM tasks',
            'sessions': 'SELECT COUNT(*) AS n FROM sessions',
        }
        return self.store.one(queries[table], ())['n']

    def set_session(self, session_id: str, **fields: str | None) -> None:
        with self.store.transaction() as connection:
            self.store.update_session(connection, session_id, **fields)


class SubmitIdempotencyTest(SubmitCase):
    def test_repeat_returns_same_task_and_other_body_conflicts(self) -> None:
        first = self.submit(request_id='api-submit-001')
        self.assertTrue(first['ok'], first)
        self.assertTrue(first['creates_session'])
        again = self.submit(request_id='api-submit-001')
        self.assertEqual((again['task_id'], again['duplicate']), (first['task_id'], True))
        self.assertEqual((self.count('tasks'), self.count('sessions')), (1, 1))
        self.assertEqual(self.submit(request_id='api-submit-001', instructions='другое')['error'], 'request-conflict')
        self.assertEqual(self.submit(request_id='api-submit-001', label='audit-b')['error'], 'request-conflict')

        self.assertEqual(self.start(request_id='api-submit-001', vm='vm-07', project='atrice', label='audit-a')
                         ['error'], 'request-conflict')
        self.assertEqual(self.count('tasks'), 1)
        outcomes = [record['outcome'] for record in self.store.audit_records() if record['operation'] == 'submit_task']
        self.assertEqual(outcomes[1], {'duplicate': first['task_id']})
        self.assertTrue(self.store.verify_audit())
        self.assertNotIn('Проверь модуль', json.dumps(self.store.audit_records(), ensure_ascii=False))

    def test_repeat_after_completion_does_not_open_new_task(self) -> None:
        first = self.submit(request_id='api-submit-002')
        self.complete(first['task_id'])
        again = self.submit(request_id='api-submit-002')
        self.assertEqual((again['task_id'], again['state'], again['duplicate']), (first['task_id'], 'completed', True))
        self.assertEqual(self.count('tasks'), 1)


class SubmitSelectionTest(SubmitCase):
    def test_reuses_own_idle_session_without_active_task(self) -> None:
        first = self.submit(label='audit-a')
        second = self.submit(label='audit-b', instructions='вторая')
        self.assertTrue(second['creates_session'])
        self.assertNotEqual(second['session_id'], first['session_id'])
        self.complete(first['task_id'])
        third = self.submit(label='любое имя', instructions='третья')
        self.assertTrue(third['ok'], third)
        self.assertEqual((third['session_id'], third['creates_session']), (first['session_id'], False))
        self.assertEqual(third['state'], 'awaiting_approval')
        self.assertEqual(self.count('sessions'), 2)

    def test_idle_selection_has_constant_query_count(self) -> None:
        queries: list[str] = []
        connect = self.store.connect

        def traced() -> sqlite3.Connection:
            connection = connect()
            connection.set_trace_callback(queries.append)
            return connection

        counts = []
        for label in ('audit-a', 'audit-b'):
            initial = self.new_session(label)
            self.complete(initial['task_id'])
            queries.clear()
            with patch.object(self.store, 'connect', traced):
                chosen = self.submit(label=label)
            self.assertEqual(chosen['session_id'], initial['session_id'])
            counts.append(sum(query.startswith('SELECT') for query in queries))
            self.complete(chosen['task_id'])
        self.assertGreater(counts[0], 0)
        self.assertEqual(counts[0], counts[1], counts)

    def test_idle_hook_does_not_override_active_task(self) -> None:
        first = self.submit()
        self.complete(first['task_id'])
        pending = self.submit(instructions='повторная проверка')
        self.assertEqual(pending['session_id'], first['session_id'])
        next_task = self.submit(label='audit-b', instructions='независимая проверка')
        self.assertTrue(next_task['creates_session'])
        self.assertNotEqual(next_task['session_id'], pending['session_id'])

    def test_same_label_is_preferred_among_free_sessions(self) -> None:
        first = self.submit(label='audit-a')
        second = self.submit(label='audit-b', instructions='вторая')
        self.complete(first['task_id'])
        self.complete(second['task_id'])
        chosen = self.submit(label='audit-b', instructions='третья')
        self.assertEqual(chosen['session_id'], second['session_id'])

    def test_sessions_not_ready_are_not_chosen(self) -> None:
        first = self.submit(label='audit-a')
        self.complete(first['task_id'])
        for fields in ({'hook_state': 'busy'}, {'hook_state': 'needs_input'}, {'hook_state': None},
                       {'status': 'interrupted', 'hook_state': 'idle'}, {'status': 'reserved', 'hook_state': 'idle'}):
            self.set_session(first['session_id'], status=fields.get('status', 'live'), hook_state=fields['hook_state'])
            task = self.submit(label='audit-b', instructions=f'проверка {fields}')
            self.assertTrue(task['ok'], task)
            self.assertTrue(task['creates_session'])
            self.assertNotEqual(task['session_id'], first['session_id'], fields)
            self.service.reject('operator', task['task_id'], 'тест')

    def test_sessions_exceed_legacy_limit_and_reuse_idle(self) -> None:
        tasks = [self.submit(label=f'audit-{index}', instructions=f'задача {index}') for index in range(18)]
        self.assertEqual(len({task['session_id'] for task in tasks}), 18)
        view = self.service.call(PRINCIPAL, 'list_sessions', {})
        self.assertEqual(len(view['sessions']), 18)
        self.assertNotIn('can_create', view['vms'][0])
        self.complete(tasks[0]['task_id'])
        self.assertEqual(self.submit(label='next')['session_id'], tasks[0]['session_id'])

    def test_label_of_busy_session_is_refused_when_creating(self) -> None:
        self.submit(label='audit-a')
        self.assertEqual(self.submit(label='audit-a', instructions='вторая')['error'], 'label-taken')

    def test_concurrent_submits_ignore_legacy_limit(self) -> None:
        service = TaskService(self.store, principals(max_sessions=1))
        results, barrier = [], threading.Barrier(4)

        def submit(index: int) -> None:
            barrier.wait()
            results.append(self.submit(service=service, request_id=f'race-{index:04d}', label=f'race-{index}',
                                       instructions=f'гонка {index}'))
        threads = [threading.Thread(target=submit, args=(index,)) for index in range(4)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(30)
        self.assertEqual(len({result['session_id'] for result in results}), 4)
        self.assertEqual((self.count('tasks'), self.count('sessions')), (4, 4))
        self.assertTrue(self.store.verify_audit())


class SubmitIsolationTest(SubmitCase):
    def setUp(self) -> None:
        super().setUp()
        shared = {'vms': {'vm-07': {'projects': {'atrice': '/home/agent/atrice', 'docs': '/home/agent/docs'},
                                    'max_sessions': 2}}}
        self.service = TaskService(self.store, Principals({'principals': {'alpha': shared, 'beta': shared}}),
                                   SensitiveText(['sk-corp-secret-key']))

    def test_other_principal_idle_session_is_never_taken(self) -> None:
        mine = self.submit(principal='alpha')
        self.complete(mine['task_id'])
        theirs = self.submit(principal='beta')
        self.assertTrue(theirs['ok'], theirs)
        self.assertTrue(theirs['creates_session'])
        self.assertNotEqual(theirs['session_id'], mine['session_id'])
        self.assertEqual(self.service.call('beta', 'get_task', {'task_id': mine['task_id']})['error'], 'unknown-task')

    def test_idle_session_of_other_project_is_not_taken(self) -> None:
        docs = self.submit(principal='alpha', project='docs', label='docs-a')
        self.complete(docs['task_id'])
        atrice = self.submit(principal='alpha', project='atrice', label='audit-a')
        self.assertTrue(atrice['creates_session'])
        self.assertNotEqual(atrice['session_id'], docs['session_id'])

        third = self.submit(principal='alpha', project='atrice', label='audit-b', instructions='ещё')
        self.assertTrue(third['creates_session'])
        self.assertNotIn(third['session_id'], {docs['session_id'], atrice['session_id']})

    def test_rights_schema_and_instructions(self) -> None:
        self.assertEqual(self.submit(principal='intruder')['error'], 'forbidden')
        self.assertEqual(self.submit(principal='alpha', vm='vm-08')['error'], 'forbidden')
        self.assertEqual(self.submit(principal='alpha', project='secret')['error'], 'forbidden')
        self.assertEqual(self.submit(principal='alpha', instructions='ключ sk-corp-secret-key')['error'],
                         'instructions-rejected')
        self.assertEqual(self.submit(principal='alpha', instructions='текст\x1b[2J')['error'], 'instructions-rejected')
        self.assertEqual(self.submit(principal='alpha', label='имя\n')['error'], 'bad-arguments')
        self.assertEqual(self.service.submit('alpha', {'request_id': 'no-label-01', 'vm': 'vm-07',
                                                       'project': 'atrice', 'instructions': 'x'})['error'],
                         'bad-arguments')
        self.assertEqual(self.submit(principal='alpha', session_id='vm-07:atr-0123456789abcdef')['error'],
                         'bad-arguments')
        self.assertEqual(self.count('tasks'), 0)
        self.assertNotIn('sk-corp-secret-key', json.dumps(self.store.audit_records(), ensure_ascii=False))

    def test_model_contract_is_unchanged(self) -> None:
        self.assertEqual(sorted(contract.TOOL_SCHEMAS), ['get_task', 'list_sessions', 'start_task'])
        result = self.service.call('alpha', 'submit_task', {'request_id': 'model-try-01', 'vm': 'vm-07',
                                                            'project': 'atrice', 'label': 'x', 'instructions': 'x'})
        self.assertEqual(result['error'], 'bad-arguments')
        self.assertEqual(self.count('tasks'), 0)


class SubmitApprovalTest(SubmitCase):
    def test_nothing_reaches_guest_without_approval_even_for_reused_session(self) -> None:
        executor = RecordingExecutor()
        dispatcher = Dispatcher(self.store, principals(), executor, contract.ReportValidator(), refresh_seconds=0)
        first = self.submit()
        self.complete(first['task_id'])
        reused = self.submit(instructions='вторая')
        self.assertFalse(reused['creates_session'])
        for _ in range(3):
            dispatcher.step()
        self.assertEqual(self.store.task(reused['task_id'])['state'], 'awaiting_approval')
        self.assertFalse([call for call in executor.calls if call[0] == 'deliver'])
        self.assertEqual([item['task_id'] for item in self.service.pending()], [reused['task_id']])
        self.service.approve('operator', reused['task_id'])
        with patch.object(executor, 'deliver', return_value=Delivery('delivered')) as deliver:
            dispatcher.step()
        deliver.assert_called_once()
        self.assertEqual(deliver.call_args.args[0], 'task-deliver')
        self.assertEqual(deliver.call_args.args[1]['task_id'], reused['task_id'])
        self.assertEqual(self.store.task(reused['task_id'])['state'], 'running')


class SubmitStandTest(StandCase):
    def submit(self, request_id: str, **arguments: Any) -> dict[str, Any]:
        arguments = dict({'request_id': request_id, 'vm': 'vm-07', 'project': 'atrice', 'label': 'audit-a',
                          'instructions': 'Проверь модуль'}, **arguments)
        return self.stand.service.submit_task(self.stand.PRINCIPAL, arguments)

    def test_tmux_c_locale_preserves_pane_fields(self) -> None:
        responder = self.stand.guest.responder
        values = ('$1', 'atr-0123456789abcdef', '%3', '500', '/dev/pts/1', '0', '0', '1')
        expected = dict(zip(responder.TASK_PANE_FIELDS, values))
        output = responder.TASK_PANE_FORMAT
        for field, value in expected.items():
            output = output.replace('#{' + field + '}', value)
        reply = subprocess.CompletedProcess([], 0, stdout=output.replace('\t', '_') + '\n')
        with patch.object(subprocess, 'run', return_value=reply):
            self.assertEqual(responder.TaskTmux.panes('=' + values[1]), [expected])
            self.assertEqual(responder.TaskTmux.panes('%3'), [expected])

    def test_cycle_to_report_and_reuse_of_same_session(self) -> None:
        first = self.submit('stand-submit-1')
        self.assertTrue(first['creates_session'], first)
        self.assertEqual(self.submit('stand-submit-1')['task_id'], first['task_id'])
        self.stand.service.approve('operator', first['task_id'])
        done = self.stand.wait_state(first['task_id'], 'completed')
        self.assertEqual(json.loads(done['report'])['outcome'], 'done')
        view = self.stand.call('get_task', task_id=first['task_id'])
        self.assertTrue(view['report']['untrusted'])
        self.stand.dispatcher.refresh()
        session = self.stand.store.session(first['session_id'])
        self.assertEqual((session['status'], session['hook_state']), ('live', 'idle'))
        second = self.submit('stand-submit-2', instructions='Проверь ещё раз')
        self.assertTrue(second['ok'], second)
        self.assertEqual((second['session_id'], second['creates_session']), (first['session_id'], False))
        self.stand.service.approve('operator', second['task_id'])
        self.stand.wait_state(second['task_id'], 'completed')
        self.assertEqual(self.prompts(session['name']), 2)
        self.assertEqual(self.stand.guest.sessions(), {session['name']})
        self.assertEqual(self.submit('stand-submit-2', instructions='Проверь ещё раз')['task_id'], second['task_id'])
        self.assertTrue(self.stand.store.verify_audit())

    def test_busy_and_reserved_sessions_are_skipped(self) -> None:
        busy = self.submit('stand-busy-01', instructions='[stand:slow=30] долгая работа')
        self.stand.service.approve('operator', busy['task_id'])
        self.stand.wait_state(busy['task_id'], 'running')
        second = self.submit('stand-busy-02', label='audit-b', instructions='Проверь другое')
        self.assertTrue(second['creates_session'], second)
        self.assertNotEqual(second['session_id'], busy['session_id'])
        third = self.submit('stand-busy-03', label='audit-c', instructions='Третья')
        self.assertTrue(third['creates_session'], third)
        self.assertNotIn(third['session_id'], {busy['session_id'], second['session_id']})
        self.stand.service.reject('operator', third['task_id'], 'тест')
        self.stand.service.reject('operator', second['task_id'], 'тест')
        self.stand.service.cancel('operator', busy['task_id'])
        self.stand.wait_state(busy['task_id'], 'cancelled')


if __name__ == '__main__':
    unittest.main()
