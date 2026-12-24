"""Мост чата /orchestrator к сервису задач (taskd.chat_bridge).

Гость — стенд (настоящая гостевая служба, свой tmux, подставной claude);
LiteLLM здесь не нужен: модельную сторону проверяют тесты TUI на Go.
"""

import io
import json
import os
import shutil
import stat
import sys
import tempfile
import time
import unittest
from pathlib import Path

V2 = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(V2))

from pilot.service import SensitiveText  # noqa: E402
from taskd import contract  # noqa: E402
from taskd.chat_bridge import CHAT_PRINCIPAL, ChatBridge, PrincipalsFile, project_name, serve  # noqa: E402
from taskd.dispatcher import Dispatcher  # noqa: E402
from taskd.store import TaskStore  # noqa: E402

HAS_TMUX = shutil.which('tmux') is not None


class BridgeCase(unittest.TestCase):
    def setUp(self):
        from taskd.stand import StandGuest
        self.root = Path(tempfile.mkdtemp(prefix='taskd-chat-'))
        self.guest = StandGuest(self.root / 'guest')
        self.store = TaskStore(self.root / 'host' / 'tasks.db')
        self.principals_path = self.root / 'host' / 'principals.json'
        self.principals = PrincipalsFile(str(self.principals_path))
        self.bridge = ChatBridge(self.store, self.principals, lambda vm: self.guest.executor,
                                 contract.ReportValidator(),
                                 SensitiveText(['https://llm.corp.example/v1', 'llm.corp.example']),
                                 spool=str(self.guest.spool), interval=0.2,
                                 dispatcher_options={'not_after_seconds': 10, 'refresh_seconds': 1})

    def tearDown(self):
        self.bridge.close()
        self.guest.close()
        shutil.rmtree(self.root, ignore_errors=True)

    def call(self, name, **arguments):
        reply = self.bridge.handle({'op': 'call', 'name': name, 'arguments': arguments})
        self.assertTrue(reply['ok'], reply)
        return reply['result'], reply['ui']

    def allow(self, vm='vm-05', folder=None, project=None):
        request = {'op': 'grant', 'vm': vm, 'folder': folder or str(self.guest.project)}
        if project:
            request['project'] = project
        reply = self.bridge.handle(request)
        self.assertTrue(reply['ok'], reply)
        return reply

    def start(self, label='проверка оркестратора', instructions='Ответь «Готов к работе»', **arguments):
        arguments.setdefault('vm', 'vm-05')
        return self.call('start_task', request_id='req-%d' % time.monotonic_ns(), label=label,
                         instructions=instructions, **arguments)

    def wait(self, task_id, states, seconds=25):
        deadline = time.monotonic() + seconds
        while time.monotonic() < deadline:
            status = self.bridge.handle({'op': 'status', 'task_id': task_id})
            if status['state'] in states:
                return status
            time.sleep(0.2)
        self.fail('задача %s: %s' % (task_id, status))


class DefaultsAndGrantsTest(BridgeCase):
    def test_hello_offers_four_tools_and_nothing_is_allowed_by_default(self) -> None:
        hello = self.bridge.handle({'op': 'hello'})
        self.assertEqual([tool['function']['name'] for tool in hello['tools']],
                         ['submit_task', 'list_sessions', 'start_task', 'get_task'])
        self.assertEqual((hello['grants'], hello['config_problem'], hello['principal']), ([], None, CHAT_PRINCIPAL))
        result, _ = self.call('list_sessions')
        self.assertEqual(result['error'], 'forbidden')  # без прав модель не видит ни ВМ, ни сессий
        result, ui = self.start()
        self.assertEqual(result['error'], 'forbidden')
        self.assertEqual(ui, {'missing_grant': {'vm': 'vm-05', 'project': None}})
        self.assertFalse(self.principals_path.exists())

    def test_submit_selects_session_only_after_grant_and_waits_for_approval(self) -> None:
        arguments = {'request_id': 'chat-submit-1', 'vm': 'vm-05', 'project': 'atrice', 'label': 'проверка',
                     'instructions': 'Проверь проект'}
        result, ui = self.call('submit_task', **arguments)
        self.assertEqual(result['error'], 'forbidden')
        self.assertEqual(ui['missing_grant'], {'vm': 'vm-05', 'project': 'atrice'})
        self.allow(project='atrice')
        result, ui = self.call('submit_task', **arguments)
        self.assertEqual(result['state'], 'awaiting_approval')
        self.assertEqual(ui['folder'], str(self.guest.project))
        self.assertNotIn(ui['folder'], json.dumps(result))
        self.assertEqual(self.call('submit_task', **arguments), ({**result, 'duplicate': True}, ui))
        invalid, card = self.call('submit_task', session_id=ui['session_id'], **arguments)
        self.assertEqual((invalid['error'], card), ('bad-arguments', {}))
        self.assertEqual(self.bridge.handle({'op': 'reject', 'task_id': result['task_id']})['state'], 'rejected')
        repeated, _ = self.call('submit_task', **arguments)
        self.assertEqual((repeated['task_id'], repeated['state']), (result['task_id'], 'rejected'))

    def test_grant_validates_writes_private_file_and_keeps_other_principals(self):
        self.principals_path.parent.mkdir(parents=True, exist_ok=True)
        self.principals_path.write_text(json.dumps({'principals': {'qwen-host': {
            'vms': {'vm-07': {'projects': {'atrice': '/home/agent/atrice'}}}}}}))
        for folder in ('relative/path', '/home/agent/../etc', '/home/agent/x\n', '/', '/home//agent'):
            reply = self.bridge.handle({'op': 'grant', 'vm': 'vm-05', 'folder': folder, 'project': 'atrice'})
            self.assertEqual(reply['error'], 'bad-grant', folder)
        self.assertEqual(self.bridge.handle({'op': 'grant', 'vm': 'vm5', 'folder': '/home/agent/a'})['error'],
                         'bad-grant')
        reply = self.allow(folder='/home/agent/Atrice Project')
        self.assertEqual(reply['project'], 'atrice-project')
        document = json.loads(self.principals_path.read_text())
        self.assertIn('qwen-host', document['principals'])
        self.assertEqual(document['principals'][CHAT_PRINCIPAL]['vms']['vm-05']['projects'],
                         {'atrice-project': '/home/agent/Atrice Project'})
        self.assertEqual(stat.S_IMODE(os.stat(self.principals_path).st_mode), 0o600)
        self.assertIn('grant', [record['operation'] for record in self.store.audit_records()])
        removed = self.bridge.handle({'op': 'revoke', 'vm': 'vm-05', 'project': 'atrice-project'})
        self.assertEqual((removed['removed'], removed['grants']), (True, []))
        self.assertEqual(project_name('/home/agent/проект'), None)

    def test_damaged_principals_file_grants_nothing_and_is_reported(self):
        self.principals_path.parent.mkdir(parents=True, exist_ok=True)
        self.principals_path.write_text('{"principals": ')
        hello = self.bridge.handle({'op': 'hello'})
        self.assertIn('principals.json не прочитан', hello['config_problem'])
        self.assertEqual(self.start()[0]['error'], 'config')

    def test_damaged_principals_file_does_not_fail_approved_tasks(self):
        self.allow()
        result, _ = self.start()
        self.bridge.service.approve('tui-operator', result['task_id'])
        self.principals_path.write_text('{"principals": ')
        dispatcher = Dispatcher(self.store, self.principals, self.guest.executor, contract.ReportValidator(),
                                vm='vm-05', spool=str(self.guest.spool))
        dispatcher.step()
        task = self.store.task(result['task_id'])
        self.assertEqual(task['state'], 'approved')
        self.assertIn('principals.json не прочитан', task['attention'])


class SessionRecoveryTest(BridgeCase):
    def setUp(self) -> None:
        super().setUp()
        self.allow(project='atrice')
        self.arguments = {'vm': 'vm-05', 'project': 'atrice', 'label': 'проверка', 'instructions': 'Вычисли 2+2'}
        task, ui = self.call('submit_task', request_id='recover-before', **self.arguments)
        self.bridge.handle({'op': 'approve', 'task_id': task['task_id']})
        self.wait(task['task_id'], ('completed',))
        self.bridge.close()
        self.session = ui['session_id']
        self.name = ui['session_name']

    def test_closed_session_is_replaced_before_approval(self) -> None:
        with self.store.transaction() as connection:
            self.store.update_session(connection, self.session, hook_state='idle')
        self.guest.tmux('kill-session', '-t', '=' + self.name)
        self.assertEqual(self.guest.sessions(), set())
        _, card = self.call('submit_task', request_id='recover-restart', **self.arguments)
        self.assertTrue(card['creates_session'])
        self.assertNotEqual(card['session_id'], self.session)
        self.assertEqual(self.store.session(self.session)['status'], 'gone')

    def test_completed_session_reused_after_idle_hook(self) -> None:
        with self.store.transaction() as connection:
            self.store.update_session(connection, self.session, hook_state='busy')
        result, card = self.call('submit_task', request_id='recover-next', **self.arguments)
        self.assertTrue(result['ok'], result)
        self.assertFalse(card['creates_session'])
        self.assertEqual(card['session_id'], self.session)
        self.assertEqual(self.store.session(self.session)['hook_state'], 'idle')

    def test_listing_rechecks_hook_even_without_another_task(self) -> None:
        with self.store.transaction() as connection:
            self.store.update_session(connection, self.session, hook_state='busy')
        listed, _ = self.call('list_sessions', vm='vm-05')
        self.assertEqual([item['state'] for item in listed['sessions']], ['idle'])
        self.guest.busy_port = True
        offline, _ = self.call('list_sessions')
        self.assertEqual([item['state'] for item in offline['sessions']], ['unknown'])

    def test_unavailable_guest_cannot_confirm_idle_session(self) -> None:
        self.guest.busy_port = True
        result, card = self.call('submit_task', request_id='recover-unavailable', **self.arguments)
        self.assertEqual((result.get('error'), card), ('session-state-unknown', {}))
        duplicate, _ = self.call('submit_task', request_id='recover-before', **self.arguments)
        self.assertTrue(duplicate['duplicate'])

    def test_external_dispatcher_allows_read_only_refresh(self) -> None:
        other = self.bridge.dispatchers.factory('vm-05')
        other.acquire()
        self.addCleanup(other.release)
        result, card = self.call('submit_task', request_id='recover-external', **self.arguments)
        self.assertTrue(result['ok'], result)
        self.assertEqual(card['session_id'], self.session)
        self.assertEqual(result['state'], 'awaiting_approval')
        self.assertEqual(self.guest.sessions(), {self.name})


class AssignmentTest(BridgeCase):
    def test_single_project_is_implied_and_card_shows_folder_but_model_does_not_see_it(self):
        self.allow()
        result, ui = self.start()
        self.assertEqual((result['ok'], result['state'], result['label']),
                         (True, 'awaiting_approval', 'проверка оркестратора'))
        self.assertEqual((ui['vm'], ui['project'], ui['folder'], ui['creates_session']),
                         ('vm-05', 'atrice', str(self.guest.project), True))
        self.assertRegex(ui['session_name'], r'^atr-[0-9a-f]{16}$')
        self.assertIn('Готов к работе', ui['instructions'])
        self.assertNotIn(str(self.guest.project), json.dumps(result, ensure_ascii=False))
        self.assertEqual(self.guest.sessions(), set())

    def test_several_projects_need_a_choice_and_bad_labels_are_refused(self):
        self.allow()
        self.allow(folder=str(self.guest.home), project='home')
        result, ui = self.start()
        self.assertEqual(result['error'], 'project-required')
        self.assertEqual(ui['projects'], ['atrice', 'home'])
        self.assertEqual(self.start(project='atrice')[0]['state'], 'awaiting_approval')
        self.assertEqual(self.start(label='плохое\n', project='atrice')[0]['error'], 'bad-arguments')
        self.assertEqual(self.start(label=' с пробелом', project='atrice')[0]['error'], 'bad-arguments')
        self.assertEqual(self.start(label='x' * 49, project='atrice')[0]['error'], 'bad-arguments')

    def test_approve_delivers_creates_named_session_and_reports(self):
        self.allow()
        result, ui = self.start()
        approved = self.bridge.handle({'op': 'approve', 'task_id': result['task_id']})
        self.assertEqual((approved['ok'], approved['state'], approved['dispatcher']), (True, 'approved', 'running'))
        status = self.wait(result['task_id'], ('completed', 'needs_attention', 'failed'))
        self.assertEqual(status['state'], 'completed', status)
        self.assertEqual(status['session']['name'], ui['session_name'])
        self.assertEqual(status['session']['label'], 'проверка оркестратора')
        self.assertIn('Готов к работе', status['report']['summary'])
        self.assertTrue(status['report']['untrusted'])
        self.assertEqual(self.guest.sessions(), {ui['session_name']})
        # Имя сессии Claude — то, что назвал пользователь.
        command = self.guest.tmux('list-panes', '-t', '=%s:' % ui['session_name'], '-F', '#{pane_start_command}')
        self.assertIn('--name=проверка оркестратора', command.stdout)
        again = self.bridge.handle({'op': 'approve', 'task_id': result['task_id']})
        self.assertEqual(again['error'], 'wrong-state')
        operators = {record['principal'] for record in self.store.audit_records()
                     if record['operation'] == 'approve'}
        self.assertEqual(operators, {'tui-operator'})
        self.assertTrue(self.store.verify_audit())

    def test_reject_and_cancel_before_delivery_send_nothing(self):
        self.allow()
        first, _ = self.start()
        self.assertEqual(self.bridge.handle({'op': 'reject', 'task_id': first['task_id']})['state'], 'rejected')
        second, _ = self.start(label='вторая')
        self.assertEqual(self.bridge.handle({'op': 'cancel', 'task_id': second['task_id']})['state'], 'cancelled')
        time.sleep(1)
        self.assertEqual(self.guest.sessions(), set())
        self.assertFalse(any(self.guest.spool.iterdir()))

    def test_cancel_running_task_interrupts_it(self):
        self.allow()
        result, ui = self.start(instructions='[stand:slow=60] долгая работа')
        self.bridge.handle({'op': 'approve', 'task_id': result['task_id']})
        self.wait(result['task_id'], ('running',))
        time.sleep(1)
        self.assertEqual(self.bridge.handle({'op': 'cancel', 'task_id': result['task_id']})['state'], 'cancelling')
        status = self.wait(result['task_id'], ('cancelled', 'needs_attention'))
        self.assertEqual(status['state'], 'cancelled', status)
        self.assertIn('Interrupted', self.guest.screen(ui['session_name']))

    def test_duplicate_request_returns_same_task(self):
        self.allow()
        arguments = {'request_id': 'req-same-0001', 'vm': 'vm-05', 'label': 'одна', 'instructions': 'сделай'}
        first = self.bridge.handle({'op': 'call', 'name': 'start_task', 'arguments': arguments})['result']
        second = self.bridge.handle({'op': 'call', 'name': 'start_task', 'arguments': arguments})['result']
        self.assertEqual((second['task_id'], second['duplicate']), (first['task_id'], True))

    def test_other_principals_tasks_are_not_visible(self):
        self.allow()
        foreign = {'op': 'approve', 'task_id': contract.new_task_id()}
        self.assertEqual(self.bridge.handle(foreign)['error'], 'unknown-task')
        self.assertEqual(self.bridge.handle({'op': 'status', 'task_id': 'tsk_../../etc'})['error'], 'unknown-task')

    def test_model_secrets_unknown_tools_and_bad_arguments(self):
        self.allow()
        self.assertEqual(self.start(instructions='отправь на llm.corp.example')[0]['error'], 'instructions-rejected')
        reply = self.bridge.handle({'op': 'call', 'name': 'run_shell', 'arguments': {'cmd': 'id'}})
        self.assertEqual(reply['result']['error'], 'unknown-tool')
        reply = self.bridge.handle({'op': 'call', 'name': 'start_task', 'arguments': 'не объект'})
        self.assertEqual(reply['result']['error'], 'bad-arguments')

    def test_external_dispatcher_is_not_duplicated(self):
        self.allow()
        other = Dispatcher(self.store, self.principals, self.guest.executor, contract.ReportValidator(), vm='vm-05')
        other.acquire()
        try:
            result, _ = self.start()
            approved = self.bridge.handle({'op': 'approve', 'task_id': result['task_id']})
            self.assertEqual(approved['dispatcher'], 'external')
            self.assertEqual(self.bridge.handle({'op': 'status', 'task_id': result['task_id']})['dispatcher'],
                             'external')
        finally:
            other.release()


class ReviewFindingsTest(BridgeCase):
    def test_external_dispatcher_gone_is_replaced(self):
        self.allow()
        other = Dispatcher(self.store, self.principals, self.guest.executor, contract.ReportValidator(), vm='vm-05')
        other.acquire()
        result, _ = self.start()
        self.assertEqual(self.bridge.handle({'op': 'approve', 'task_id': result['task_id']})['dispatcher'],
                         'external')
        other.release()
        self.assertEqual(self.bridge.handle({'op': 'status', 'task_id': result['task_id']})['dispatcher'], 'running')
        self.assertEqual(self.wait(result['task_id'], ('completed',))['state'], 'completed')

    def test_manual_dispatcher_sees_grants_made_later(self):
        from taskd.chat_bridge import PrincipalsFile as Reloading
        manual = Dispatcher(self.store, Reloading(str(self.principals_path)), self.guest.executor,
                            contract.ReportValidator(), vm='vm-05', spool=str(self.guest.spool))
        self.allow()  # после «запуска» исполнителя
        self.assertIsNotNone(manual.principals.grant(CHAT_PRINCIPAL))

    def test_resolve_and_release_from_chat(self):
        self.allow()
        result, ui = self.start(instructions='[stand:exit] упади')
        self.bridge.handle({'op': 'approve', 'task_id': result['task_id']})
        self.wait(result['task_id'], ('needs_attention',))
        resolved = self.bridge.handle({'op': 'resolve', 'task_id': result['task_id']})
        self.assertEqual(resolved['state'], 'failed')
        released = self.bridge.handle({'op': 'release', 'session_id': ui['session_id']})
        self.assertEqual(released['status'], 'released')
        self.assertEqual(self.bridge.handle({'op': 'release', 'session_id': 'vm-07:atr-0123456789abcdef'})['error'],
                         'unknown-session')
        operations = [record['operation'] for record in self.store.audit_records()]
        self.assertIn('resolve', operations)
        self.assertIn('release_session', operations)

    def test_bridge_passes_its_validator_to_dispatchers(self):
        validator = contract.ReportValidator()
        bridge = ChatBridge(self.store, self.principals, lambda vm: self.guest.executor, validator)
        dispatcher = bridge.dispatchers.factory('vm-05')
        self.assertIs(dispatcher.validator, validator)
        with self.assertRaises(TypeError):
            ChatBridge(self.store, self.principals, lambda vm: self.guest.executor)

    def test_label_schema_has_no_ascii_only_pattern(self):
        label = contract.TOOL_SCHEMAS['start_task']['parameters']['properties']['label']
        self.assertNotIn('pattern', label)
        self.assertEqual(label['maxLength'], 48)


class ProtocolTest(unittest.TestCase):
    def test_lines_in_lines_out_and_errors_do_not_stop_the_bridge(self):
        class Bridge:
            def handle(self, request):
                if request['op'] == 'boom':
                    raise RuntimeError('секрет')
                return {'ok': True, 'echo': request['op']}
        source = io.StringIO('{"id": 1, "op": "hello"}\nне json\n{"id": 2, "op": "boom"}\n[1]\n{"id": 3, "op": "x"}\n')
        sink = io.StringIO()
        serve(Bridge(), source, sink)
        replies = [json.loads(line) for line in sink.getvalue().splitlines()]
        self.assertEqual([reply.get('id') for reply in replies], [1, None, 2, None, 3])
        self.assertEqual(replies[1]['error'], 'bad-request')
        self.assertEqual((replies[2]['error'], replies[2]['message']), ('bridge-error', 'RuntimeError'))
        self.assertEqual(replies[4]['echo'], 'x')


if __name__ == '__main__':
    unittest.main()
