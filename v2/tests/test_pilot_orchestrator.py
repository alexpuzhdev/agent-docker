"""Пилот оркестратора на Ollama: сервис, клиент Ollama, MCP и сценарий целиком.

Endpoint Ollama подставной (pilot.fake_ollama), рабочие сессии — процессы-
заглушки. Ни корпоративной сети, ни tmux, ни управляемых сессий atrice тест
не касается. Проверяется протокол и обвязка, а не качество решений модели.
"""

import contextlib
import http.client
import io
import json
import os
import stat
import sys
import tempfile
import unittest
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
import threading
import time

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from pilot.chat_providers import OllamaChatProvider, ToolCall  # noqa: E402
from pilot.contract import ACTION_SCHEMA, ActionParser, SchemaViolation, ToolCatalog  # noqa: E402
from pilot.fake_ollama import FakeOllama  # noqa: E402
from pilot.mcp_http import McpToolClient, McpToolServer  # noqa: E402
from pilot.ollama_client import (BasicCredentials, OllamaEndpoint, OllamaError,  # noqa: E402
                                 ToolsUnsupported)
from pilot.orchestrator import InProcessGateway, OrchestratorLoop  # noqa: E402
from pilot import run_pilot  # noqa: E402
from pilot.service import (AccessPolicy, ApprovalGate, AuditLog, FakeWorkerPool,  # noqa: E402
                           OrchestratorService, SensitiveText, SessionRecord)

PRINCIPAL = 'orchestrator-pilot'
DOCS, TESTS = (session.id for session in FakeWorkerPool.SESSIONS)
FOREIGN = SessionRecord('0d6c1e3f-5b4a-4f2e-9c8d-7a6b5c4d3e2f', 'managed-real', 'Чужая сессия.')
PASSWORD = 'corp-Secret-42'


def quiet(function, *arguments):
    with contextlib.redirect_stdout(io.StringIO()) as output:
        code = function(*arguments)
    return code, output.getvalue()


class ServiceFixture:
    def __init__(self, directory, preapproved=True, sensitive=('ollama.corp.example',)):
        self.workers = FakeWorkerPool(extra_sessions=[FOREIGN])
        self.audit = AuditLog(Path(directory) / 'audit.jsonl')
        self.service = OrchestratorService(
            directory=self.workers, workers=self.workers,
            policy=AccessPolicy({PRINCIPAL: {DOCS, TESTS}}),
            approvals=ApprovalGate(preapproved_sessions=[DOCS, TESTS] if preapproved else []),
            audit=self.audit, sensitive=SensitiveText(sensitive))

    def finish(self, task_id):
        return self.service.get_task(PRINCIPAL, task_id, wait_seconds=10)['task']


class ServiceRulesTest(unittest.TestCase):
    """Права, подтверждения, повторы и аудит решает сервис, а не модель."""

    def setUp(self):
        self.directory = tempfile.mkdtemp()
        self.fixture = ServiceFixture(self.directory)
        self.service = self.fixture.service
        self.addCleanup(self.fixture.workers.close)

    def test_list_shows_only_granted_sessions(self):
        listed = self.service.list_sessions(PRINCIPAL)['sessions']
        self.assertEqual({item['session_id'] for item in listed}, {DOCS, TESTS})
        self.assertEqual(self.service.list_sessions('stranger')['sessions'], [])

    def test_assign_to_foreign_or_invented_session_is_refused(self):
        self.assertEqual(self.service.assign_task(PRINCIPAL, FOREIGN.id, 'x')['error'], 'forbidden-session')
        self.assertEqual(self.service.assign_task(PRINCIPAL, 'pilot-tests', 'x')['error'], 'bad-session-id')
        self.assertEqual(self.service.assign_task('stranger', DOCS, 'x')['error'], 'forbidden-session')

    def test_repeat_assignment_returns_same_task(self):
        first = self.service.assign_task(PRINCIPAL, DOCS, 'Обнови README.')
        second = self.service.assign_task(PRINCIPAL, DOCS, '  Обнови   README. ')
        self.assertFalse(first['deduplicated'])
        self.assertTrue(second['deduplicated'])
        self.assertEqual(first['task']['task_id'], second['task']['task_id'])
        self.assertEqual(len(self.fixture.workers.delivered), 1)

    def test_busy_session_refuses_other_task(self):
        self.service.approvals = ApprovalGate()  # задача повиснет в awaiting_approval
        self.service.assign_task(PRINCIPAL, DOCS, 'Первая.')
        self.assertEqual(self.service.assign_task(PRINCIPAL, DOCS, 'Вторая.')['error'], 'session-busy')

    def test_revision_rules(self):
        task = self.service.assign_task(PRINCIPAL, TESTS, 'Тест.')['task']
        early = self.service.assign_task(PRINCIPAL, TESTS, 'Доработка ранняя.', task['task_id'])
        self.assertEqual(early['error'], 'bad-revision')
        self.fixture.finish(task['task_id'])
        other_session = self.service.assign_task(PRINCIPAL, DOCS, 'Доработка.', task['task_id'])
        self.assertEqual(other_session['error'], 'bad-revision')
        revision = self.service.assign_task(PRINCIPAL, TESTS, 'Доработка 1.', task['task_id'])
        self.assertTrue(revision['ok'])
        self.fixture.finish(revision['task']['task_id'])
        second = self.service.assign_task(PRINCIPAL, TESTS, 'Доработка 2.', task['task_id'])
        self.assertEqual(second['error'], 'revision-limit')

    def test_model_endpoint_in_instructions_is_refused(self):
        result = self.service.assign_task(PRINCIPAL, DOCS, 'Используй https://ollama.corp.example/api/chat')
        self.assertEqual(result['error'], 'forbidden-content')
        self.assertEqual(self.fixture.workers.delivered, [])

    def test_other_principal_cannot_read_task(self):
        task = self.service.assign_task(PRINCIPAL, DOCS, 'README.')['task']
        self.assertEqual(self.service.get_task('stranger', task['task_id'])['error'], 'unknown-task')

    def test_approval_is_required_and_belongs_to_operator(self):
        self.service.approvals = ApprovalGate()
        task = self.service.assign_task(PRINCIPAL, DOCS, 'README.')['task']
        self.assertEqual(task['state'], 'awaiting_approval')
        self.assertEqual(self.service.get_task(PRINCIPAL, task['task_id'])['task']['state'], 'awaiting_approval')
        self.assertEqual(self.fixture.workers.delivered, [])
        self.assertNotIn('approve', ToolCatalog().schemas)
        self.service.approve('operator', task['task_id'])
        self.assertEqual(self.fixture.finish(task['task_id'])['state'], 'completed')

    def test_rejected_task_reaches_nobody(self):
        self.service.approvals = ApprovalGate()
        task = self.service.assign_task(PRINCIPAL, DOCS, 'README.')['task']
        self.service.reject('operator', task['task_id'])
        self.assertEqual(self.service.get_task(PRINCIPAL, task['task_id'])['task']['state'], 'rejected')
        self.assertEqual(self.fixture.workers.delivered, [])

    def test_audit_chain_detects_tampering(self):
        task = self.service.assign_task(PRINCIPAL, DOCS, 'README.')['task']
        self.fixture.finish(task['task_id'])
        self.assertTrue(self.fixture.audit.verify())
        operations = [record['operation'] for record in self.fixture.audit.records()]
        for expected in ('preapprove', 'assign_task', 'preapproved', 'task_finished', 'get_task'):
            self.assertIn(expected, operations)
        path = self.fixture.audit.path
        self.assertEqual(stat.S_IMODE(os.stat(path).st_mode), 0o600)
        lines = path.read_text().splitlines()
        record = json.loads(lines[1])
        record['principal'] = 'someone-else'
        lines[1] = json.dumps(record, ensure_ascii=False, sort_keys=True)
        path.write_text('\n'.join(lines) + '\n')
        self.assertFalse(self.fixture.audit.verify())

    def test_worker_does_not_inherit_model_credentials(self):
        os.environ['OLLAMA_PILOT_PASSWORD'] = PASSWORD
        try:
            task = self.service.assign_task(PRINCIPAL, DOCS, 'README.')['task']
            result = json.loads(self.fixture.finish(task['task_id'])['result'])
        finally:
            del os.environ['OLLAMA_PILOT_PASSWORD']
        self.assertNotIn('OLLAMA_PILOT_PASSWORD', result['environment_names'])
        self.assertTrue(set(result['environment_names']) <=
                        {'PATH', 'LANG', 'LC_ALL', 'PILOT_TASK_ID', 'PILOT_SESSION_LABEL', 'LC_CTYPE'})


class ContractTest(unittest.TestCase):
    def test_action_parser_checks_fields_per_action(self):
        parser = ActionParser()
        self.assertEqual(parser.parse({'action': 'list_sessions'}), ('list_sessions', {}))
        for bad in ({'action': 'assign_task', 'session_id': DOCS},
                    {'action': 'get_task', 'task_id': 'not-a-uuid'},
                    {'action': 'list_sessions', 'task_id': DOCS},
                    {'action': 'delete_everything'},
                    {'action': 'final', 'answer': 'x', 'extra': 1},
                    {'action': 'get_task', 'task_id': DOCS, 'wait_seconds': 999}):
            with self.assertRaises(SchemaViolation, msg=bad):
                parser.parse(bad)

    def test_loosened_format_keeps_strict_validation(self):
        relaxed = OrchestratorLoop.loosened(ACTION_SCHEMA)
        self.assertNotIn('pattern', relaxed['properties']['task_id'])
        self.assertIn('pattern', ACTION_SCHEMA['properties']['task_id'])

    def test_tool_specs_in_both_formats(self):
        catalog = ToolCatalog()
        self.assertEqual([tool['function']['name'] for tool in catalog.ollama_tools()],
                         ['list_sessions', 'assign_task', 'get_task'])
        self.assertEqual([tool['name'] for tool in catalog.mcp_tools()],
                         ['list_sessions', 'assign_task', 'get_task'])


class OllamaClientTest(unittest.TestCase):
    """HTTPS, Basic, отсутствие перенаправлений и stream:false."""

    @classmethod
    def setUpClass(cls):
        cls.directory = tempfile.mkdtemp()
        cls.authority = run_pilot.TestCertificateAuthority(cls.directory).create()
        cls.fake = FakeOllama(password=PASSWORD, certificate=str(cls.authority.server_certificate),
                              private_key=str(cls.authority.server_key)).start()

    @classmethod
    def tearDownClass(cls):
        cls.fake.stop()

    def endpoint(self, host='localhost', password=PASSWORD, ca_file=True):
        return OllamaEndpoint(self.fake.url(host=host, prefix='/ollama'), BasicCredentials('pilot', password),
                              ca_file=str(self.authority.ca_certificate) if ca_file else None)

    def test_tags_through_trusted_chain_and_path_prefix(self):
        self.assertIn('qwen2.5-coder:32b', self.endpoint().tags())
        self.assertEqual(self.fake.requests[-1]['path'], '/ollama/api/tags')

    def test_untrusted_chain_is_refused(self):
        with self.assertRaises(OllamaError) as caught:
            self.endpoint(ca_file=False).tags()
        self.assertIn('CERTIFICATE_VERIFY_FAILED', caught.exception.message)

    def test_hostname_mismatch_is_refused(self):
        with self.assertRaises(OllamaError) as caught:
            self.endpoint(host='127.0.0.1').tags()
        self.assertIn('CERTIFICATE_VERIFY_FAILED', caught.exception.message)

    def test_wrong_password_is_401(self):
        with self.assertRaises(OllamaError) as caught:
            self.endpoint(password='wrong-password').tags()
        self.assertEqual(caught.exception.status, 401)

    def test_chat_sends_stream_false_and_tools(self):
        reply = self.endpoint().chat('qwen2.5-coder:32b', [{'role': 'user', 'content': 'ЗАДАЧА: x'}],
                                     tools=ToolCatalog().ollama_tools())
        self.assertEqual(reply['message']['tool_calls'][0]['function']['name'], 'list_sessions')
        body = self.fake.requests[-1]['body']
        self.assertIs(body['stream'], False)
        self.assertEqual(len(body['tools']), 3)

    def test_plain_http_and_userinfo_are_refused(self):
        for url in ('http://ollama.corp.example', 'https://user:pw@ollama.corp.example', 'ftp://x'):
            with self.assertRaises(ValueError, msg=url):
                OllamaEndpoint(url)
        with self.assertRaises(ValueError):
            OllamaEndpoint('http://127.0.0.1:1')  # даже петля — только с явным флагом

    def test_credentials_never_printed_and_file_must_be_private(self):
        credentials = BasicCredentials('pilot', PASSWORD)
        self.assertNotIn(PASSWORD, repr(credentials))
        path = Path(self.directory) / 'credentials'
        path.write_text('pilot:%s\n' % PASSWORD)
        os.chmod(path, 0o644)
        with self.assertRaises(PermissionError):
            BasicCredentials.from_file(path)
        os.chmod(path, 0o600)
        self.assertEqual(BasicCredentials.from_file(path).header(), credentials.header())

    def test_redirect_is_not_followed(self):
        class Redirect(BaseHTTPRequestHandler):
            def log_message(self, *arguments):
                pass

            def do_GET(self):
                self.send_response(302)
                self.send_header('Location', 'http://127.0.0.2:9/steal')
                self.send_header('Content-Length', '0')
                self.end_headers()

        server = ThreadingHTTPServer(('127.0.0.1', 0), Redirect)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        try:
            endpoint = OllamaEndpoint('http://127.0.0.1:%d' % server.server_address[1],
                                      BasicCredentials('pilot', PASSWORD), allow_loopback_http=True)
            with self.assertRaises(OllamaError) as caught:
                endpoint.tags()
            self.assertEqual(caught.exception.status, 302)
        finally:
            server.shutdown()
            server.server_close()

    def test_tools_unsupported_is_recognised(self):
        fake = FakeOllama(password=PASSWORD, mode='no-tools').start()
        try:
            endpoint = OllamaEndpoint(fake.url(), BasicCredentials('pilot', PASSWORD), allow_loopback_http=True)
            with self.assertRaises(ToolsUnsupported):
                endpoint.chat('qwen2.5-coder:32b', [{'role': 'user', 'content': 'x'}],
                              tools=ToolCatalog().ollama_tools())
        finally:
            fake.stop()


class McpTransportTest(unittest.TestCase):
    """Streamable HTTP: сессия, заголовки, токен, Origin, ошибки инструментов."""

    def setUp(self):
        self.fixture = ServiceFixture(tempfile.mkdtemp())
        self.server = McpToolServer(self.fixture.service, {'good-token': PRINCIPAL},
                                    allowed_origins={'http://127.0.0.1'}).start()
        self.addCleanup(self.fixture.workers.close)

    def tearDown(self):
        self.server.stop()

    def raw(self, method='POST', body=None, headers=None):
        merged = {'Content-Type': 'application/json', 'Accept': 'application/json, text/event-stream',
                  'Authorization': 'Bearer good-token'}
        merged.update(headers or {})
        data = json.dumps(body).encode() if body is not None else None
        request = urllib.request.Request(self.server.url, data=data, headers=merged, method=method)
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        try:
            with opener.open(request, timeout=10) as response:
                return response.status, response.headers, response.read()
        except urllib.error.HTTPError as error:
            return error.code, error.headers, error.read()

    def test_full_session(self):
        client = McpToolClient(self.server.url, 'good-token')
        self.assertEqual(client.initialize()['protocolVersion'], '2025-06-18')
        self.assertEqual(len(client.list_tools()), 3)
        listed = client.call('list_sessions', {})
        self.assertEqual(len(listed['sessions']), 2)
        refused = client.call('assign_task', {'session_id': DOCS})
        self.assertEqual(refused['error'], 'bad-arguments')
        session_id = client.session_id
        client.close()
        status, _, _ = self.raw(body={'jsonrpc': '2.0', 'id': 9, 'method': 'tools/list'},
                                headers={'Mcp-Session-Id': session_id})
        self.assertEqual(status, 404)

    def test_transport_refusals(self):
        initialize = {'jsonrpc': '2.0', 'id': 1, 'method': 'initialize',
                      'params': {'protocolVersion': '2025-03-26', 'capabilities': {}}}
        status, headers, body = self.raw(body=initialize)
        self.assertEqual(status, 200)
        self.assertEqual(json.loads(body)['result']['protocolVersion'], '2025-03-26')
        session = {'Mcp-Session-Id': headers['Mcp-Session-Id']}
        listing = {'jsonrpc': '2.0', 'id': 2, 'method': 'tools/list'}
        cases = [
            (dict(headers={'Authorization': 'Bearer wrong'}, body=initialize), 401),
            (dict(headers={'Origin': 'http://evil.example'}, body=initialize), 403),
            (dict(body=listing), 400),  # без Mcp-Session-Id
            (dict(body=listing, headers={'Mcp-Session-Id': 'nope'}), 404),
            (dict(body=listing, headers=dict(session, **{'MCP-Protocol-Version': '1999-01-01'})), 400),
            (dict(method='GET', headers=session), 405),
            (dict(body=[listing], headers=session), 400),  # пакет JSON-RPC
            (dict(body={'jsonrpc': '2.0', 'method': 'notifications/initialized'}, headers=session), 202),
            (dict(body=listing, headers=dict(session, Accept='text/html')), 406),
        ]
        for arguments, expected in cases:
            self.assertEqual(self.raw(**arguments)[0], expected, arguments)

    def test_server_refuses_non_loopback_bind(self):
        with self.assertRaises(ValueError):
            McpToolServer(self.fixture.service, {}, host='0.0.0.0')

    def test_event_stream_reply_is_parsed(self):
        body = b'event: message\ndata: {"jsonrpc":"2.0","id":7,"result":{"ok":1}}\n\n'
        self.assertEqual(McpToolClient.from_event_stream(body, 7)['result'], {'ok': 1})


class PilotScenarioTest(unittest.TestCase):
    """Сценарий целиком через точку входа run_pilot: модель -> MCP -> сервис -> заглушки."""

    def demo(self, *extra):
        return quiet(run_pilot.main, ['demo', '--approve', 'preapproved', *extra])

    def verdict(self, output):
        return json.loads(output[output.index('\n{') + 1:])

    def test_tools_mode(self):
        code, output = self.demo()
        self.assertEqual(code, 0, output)
        self.assertEqual(self.verdict(output)['mode'], 'tools')

    def test_https_fake_with_trusted_chain(self):
        code, output = self.demo('--fake-tls')
        self.assertEqual(code, 0, output)
        self.assertIn('https://localhost', output)

    def test_schema_fallback_when_tools_unsupported(self):
        code, output = self.demo('--fake-mode', 'no-tools')
        self.assertEqual(code, 0, output)
        verdict = self.verdict(output)
        self.assertEqual(verdict['mode'], 'schema')
        self.assertIn('tools-unsupported', verdict['deviations'][0])

    def test_schema_fallback_when_call_arrives_as_text(self):
        code, output = self.demo('--fake-mode', 'text-tool-calls')
        self.assertEqual(code, 0, output)
        self.assertEqual(self.verdict(output)['deviations'], ['text-tool-call'])

    def test_strict_tools_mode_does_not_switch_silently(self):
        code, output = self.demo('--fake-mode', 'text-tool-calls', '--mode', 'tools')
        self.assertEqual(code, 1)
        self.assertEqual(self.verdict(output)['stopped'], 'text-tool-call')

    def test_model_repeat_does_not_assign_twice(self):
        code, output = self.demo('--fake-mode', 'repeat-assign')
        self.assertEqual(code, 0, output)
        self.assertIn('(повтор)', output)

    def test_session_choice_follows_task(self):
        code, output = self.demo('--task', 'Обнови раздел README о запуске.', '--expect-session', 'pilot-docs')
        self.assertEqual(code, 0, output)

    def test_operator_rejection_stops_scenario(self):
        fixture = ServiceFixture(tempfile.mkdtemp(), preapproved=False)
        console = run_pilot.OperatorConsole(fixture.service, 'operator', decide=lambda task: False).start()
        fake = FakeOllama(password=PASSWORD).start()
        try:
            endpoint = OllamaEndpoint(fake.url(), BasicCredentials('pilot', PASSWORD), allow_loopback_http=True)
            loop = OrchestratorLoop(OllamaChatProvider(endpoint, 'qwen2.5-coder:32b'),
                                    InProcessGateway(fixture.service, PRINCIPAL))
            report = loop.run('Добавь тест.', 'Доработай.')
        finally:
            console.stop()
            fake.stop()
        self.assertIn('rejected', report.final)
        self.assertEqual(fixture.workers.delivered, [])

    def test_operator_approval_lets_scenario_finish(self):
        fixture = ServiceFixture(tempfile.mkdtemp(), preapproved=False)
        self.addCleanup(fixture.workers.close)
        approved = []
        console = run_pilot.OperatorConsole(fixture.service, 'operator',
                                            decide=lambda task: approved.append(task['task_id']) or True).start()
        fake = FakeOllama(password=PASSWORD).start()
        try:
            endpoint = OllamaEndpoint(fake.url(), BasicCredentials('pilot', PASSWORD), allow_loopback_http=True)
            loop = OrchestratorLoop(OllamaChatProvider(endpoint, 'qwen2.5-coder:32b'),
                                    InProcessGateway(fixture.service, PRINCIPAL))
            report = loop.run('Добавь тест.', 'Доработай.')
        finally:
            console.stop()
            fake.stop()
        self.assertEqual(len(approved), 2)
        self.assertIn('Доработка выполнена', report.final)

    def test_format_errors_stop_the_loop(self):
        class GarbageEndpoint:
            def sensitive_fragments(self):
                return []

            def chat(self, *arguments, **options):
                return {'message': {'content': '{"action": "rm -rf"}'}}

        fixture = ServiceFixture(tempfile.mkdtemp())
        loop = OrchestratorLoop(OllamaChatProvider(GarbageEndpoint(), 'm'), InProcessGateway(fixture.service, PRINCIPAL),
                                mode='schema')
        report = loop.run('x', 'y')
        self.assertEqual(report.stopped, 'format-errors')
        self.assertEqual(report.calls, [])


class ProbeTest(unittest.TestCase):
    """probe — то, что оператор запустит на корпоративном хосте."""

    def run_probe(self, mode):
        directory = tempfile.mkdtemp()
        authority = run_pilot.TestCertificateAuthority(directory).create()
        fake = FakeOllama(password=PASSWORD, mode=mode, certificate=str(authority.server_certificate),
                          private_key=str(authority.server_key)).start()
        credentials = Path(directory) / 'credentials'
        credentials.write_text('pilot:%s\n' % PASSWORD)
        os.chmod(credentials, 0o600)
        try:
            code, output = quiet(run_pilot.main, ['probe', '--ollama-url', fake.url(host='localhost'),
                                                  '--credentials-file', str(credentials),
                                                  '--ca-file', str(authority.ca_certificate)])
        finally:
            fake.stop()
        self.assertNotIn(PASSWORD, output)
        return code, json.loads(output[output.index('\n{') + 1:])['results']

    def test_probe_with_tools(self):
        code, results = self.run_probe('tools')
        self.assertEqual(code, 0, results)
        self.assertTrue(all(item['ok'] for item in results.values()), results)

    def test_probe_without_tools_relies_on_schema(self):
        code, results = self.run_probe('no-tools')
        self.assertEqual(code, 0)
        self.assertFalse(results['tools_roundtrip']['ok'])
        self.assertTrue(results['schema_fallback']['ok'])

    def test_probe_detects_textual_tool_calls(self):
        _, results = self.run_probe('text-tool-calls')
        self.assertIn('текстом', results['tools_roundtrip']['detail'])



class SlowStartPool(FakeWorkerPool):
    """Запуск рабочего занимает время: окно, в котором опрос раньше видел «failed»."""

    def start(self, session, task_id, instructions):
        time.sleep(0.3)
        super().start(session, task_id, instructions)


class SlowFinishPool(FakeWorkerPool):
    """Завершение замечается медленно: два опроса успевают войти одновременно."""

    def poll(self, task_id):
        state, result = super().poll(task_id)
        if state != 'running':
            time.sleep(0.2)
        return state, result


class ReviewFindingsTest(unittest.TestCase):
    """Воспроизведения замечаний независимого ревью."""

    def setUp(self):
        self.fixture = ServiceFixture(tempfile.mkdtemp())
        self.service = self.fixture.service
        self.addCleanup(self.fixture.workers.close)

    def use_pool(self, pool_class, preapproved=True):
        self.fixture.workers.close()
        pool = pool_class()
        self.addCleanup(pool.close)
        self.service.directory = self.service.workers = self.fixture.workers = pool
        if not preapproved:
            self.service.approvals = ApprovalGate()
        return pool

    def test_revision_of_revision_counts_against_limit(self):
        base = self.service.assign_task(PRINCIPAL, TESTS, 'База.')['task']
        self.fixture.finish(base['task_id'])
        first = self.service.assign_task(PRINCIPAL, TESTS, 'Доработка 1.', base['task_id'])['task']
        self.fixture.finish(first['task_id'])
        chained = self.service.assign_task(PRINCIPAL, TESTS, 'Доработка 2.', first['task_id'])
        self.assertEqual(chained.get('error'), 'revision-limit')

    def test_polling_during_approval_does_not_fail_task(self):
        pool = self.use_pool(SlowStartPool, preapproved=False)
        task = self.service.assign_task(PRINCIPAL, DOCS, 'README.')['task']
        seen = []
        poller = threading.Thread(target=lambda: seen.append(
            self.service.get_task(PRINCIPAL, task['task_id'], wait_seconds=5)['task']['state']))
        poller.start()
        time.sleep(0.1)
        self.service.approve('operator', task['task_id'])
        poller.join()
        self.assertEqual(seen, ['completed'])
        again = self.service.assign_task(PRINCIPAL, DOCS, 'README.')
        self.assertTrue(again['deduplicated'])
        self.assertEqual(len(pool.delivered), 1)

    def test_concurrent_polls_finish_task_once(self):
        self.use_pool(SlowFinishPool)
        task = self.service.assign_task(PRINCIPAL, DOCS, 'README.')['task']
        time.sleep(0.5)  # заглушка успевает завершиться
        errors = []

        def poll():
            try:
                self.service.get_task(PRINCIPAL, task['task_id'], wait_seconds=2)
            except Exception as error:  # noqa: BLE001 — проверяем именно отсутствие исключений
                errors.append(error)

        threads = [threading.Thread(target=poll) for _ in range(4)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        self.assertEqual(errors, [])
        finished = [record for record in self.fixture.audit.records() if record['operation'] == 'task_finished']
        self.assertEqual(len(finished), 1)

    def test_spoofing_characters_are_refused(self):
        for text in ('rm -rf /\rОбнови README', 'README ‮тxt', 'README\x85', 'a​b'):
            self.assertEqual(self.service.assign_task(PRINCIPAL, DOCS, text).get('error'), 'bad-instructions',
                             repr(text))
        self.assertTrue(self.service.assign_task(PRINCIPAL, DOCS, 'Строка 1\n\tстрока 2')['ok'])

    def test_production_wiring_refuses_model_password(self):
        endpoint = OllamaEndpoint('https://ollama.corp.example/ollama', BasicCredentials('pilot', 'p"a\\ss-42'))
        service = run_pilot.build_service(endpoint, self.fixture.workers, self.fixture.audit, preapproved=False)
        for leaked in ('p"a\\ss-42', endpoint.credentials.header(), 'ollama.corp.example'):
            self.assertEqual(service.assign_task(run_pilot.PRINCIPAL, DOCS, 'см. ' + leaked).get('error'),
                             'forbidden-content', leaked)

    def test_outbound_guard_sees_quotes_in_password(self):
        from pilot.orchestrator import OutboundGuard
        with self.assertRaises(SchemaViolation):
            OutboundGuard(['p"a\\ss-42']).check({'instructions': 'x p"a\\ss-42 y'})

    def test_fenced_and_empty_text_tool_calls(self):
        self.assertTrue(OrchestratorLoop.looks_like_tool_call(
            'Вызываю:\n```json\n{"name": "list_sessions", "arguments": {}}\n```'))
        self.assertFalse(OrchestratorLoop.looks_like_tool_call(None))
        self.assertFalse(OrchestratorLoop.looks_like_tool_call('Готово, итог: всё сделано.'))

    def test_schema_switch_with_string_arguments(self):
        history = [{'role': 'system', 'content': 's'},
                   {'role': 'assistant', 'content': '', 'tool_calls': [ToolCall('call_1', 'get_task', {'task_id': DOCS})]},
                   {'role': 'tool', 'call': ToolCall('call_1', 'get_task', {'task_id': DOCS}), 'content': '{}'}]
        converted = OrchestratorLoop.to_schema_history(history)
        self.assertEqual(json.loads(converted[1]['content']), {'action': 'get_task', 'task_id': DOCS})

        class StringArgumentsEndpoint:
            turns = 0

            def sensitive_fragments(self):
                return []

            def chat(self, model, messages, tools=None, response_format=None, options=None):
                StringArgumentsEndpoint.turns += 1
                if StringArgumentsEndpoint.turns == 1:
                    return {'message': {'content': '', 'tool_calls': [
                        {'function': {'name': 'list_sessions', 'arguments': '{}'}}]}}
                if StringArgumentsEndpoint.turns == 2:
                    return {'message': {'content': '{"name": "get_task", "arguments": {}}'}}
                return {'message': {'content': json.dumps({'action': 'final', 'answer': 'ok'})}}

        loop = OrchestratorLoop(OllamaChatProvider(StringArgumentsEndpoint(), 'm'),
                                InProcessGateway(self.service, PRINCIPAL))
        report = loop.run('x', 'y')
        self.assertEqual((report.mode, report.final), ('schema', 'ok'))


class McpRobustnessTest(unittest.TestCase):
    def setUp(self):
        self.fixture = ServiceFixture(tempfile.mkdtemp())
        self.addCleanup(self.fixture.workers.close)
        self.server = McpToolServer(self.fixture.service, {'good-token': PRINCIPAL},
                                    allowed_origins={'http://127.0.0.1'}).start()
        self.addCleanup(self.server.stop)
        self.client = McpToolClient(self.server.url, 'good-token')
        self.client.initialize()

    def connection(self) -> http.client.HTTPConnection:
        host, port = self.server.server.server_address[:2]
        connection = http.client.HTTPConnection(host, port, timeout=5)
        self.addCleanup(connection.close)
        return connection

    def exchange(self, connection, body, headers):
        merged = {'Content-Type': 'application/json', 'Accept': 'application/json',
                  'Authorization': 'Bearer good-token', 'Mcp-Session-Id': self.client.session_id}
        merged.update(headers)
        connection.request('POST', '/mcp', body=body, headers=merged)
        response = connection.getresponse()
        return response.status, response.read()

    def test_malformed_params_get_jsonrpc_errors(self):
        connection = self.connection()
        status, body = self.exchange(connection, json.dumps(
            {'jsonrpc': '2.0', 'id': 5, 'method': 'tools/call', 'params': ['x']}), {})
        self.assertEqual(json.loads(body)['error']['code'], -32602)
        status, body = self.exchange(connection, json.dumps(
            {'jsonrpc': '2.0', 'id': 6, 'method': 'tools/call', 'params': {'name': 'drop_all', 'arguments': {}}}), {})
        self.assertEqual(json.loads(body)['error']['code'], -32602)

    def test_bad_content_length_is_400(self):
        for value in ('abc', '-5'):
            connection = self.connection()
            connection.putrequest('POST', '/mcp')
            for name, item in {'Content-Type': 'application/json', 'Accept': 'application/json',
                               'Authorization': 'Bearer good-token', 'Content-Length': value}.items():
                connection.putheader(name, item)
            connection.endheaders(b'{}')
            self.assertEqual(connection.getresponse().status, 400, value)

    def test_service_exception_becomes_internal_error(self):
        def broken(*arguments):
            raise RuntimeError('сбой')
        self.fixture.service.list_sessions = broken
        _, body = self.exchange(self.connection(), json.dumps(
            {'jsonrpc': '2.0', 'id': 7, 'method': 'tools/call', 'params': {'name': 'list_sessions', 'arguments': {}}}),
            {})
        self.assertEqual(json.loads(body)['error']['code'], -32603)
        self.assertNotIn('сбой', body.decode())

    def test_keep_alive_survives_early_refusal(self):
        connection = self.connection()
        listing = json.dumps({'jsonrpc': '2.0', 'id': 8, 'method': 'tools/list'})
        status, _ = self.exchange(connection, listing, {'Authorization': 'Bearer wrong'})
        self.assertEqual(status, 401)
        try:
            status, body = self.exchange(connection, listing, {})
        except (ConnectionError, OSError):
            # Сервер закрыл соединение после отказа — тогда новый запрос по новому соединению.
            status, body = self.exchange(self.connection(), listing, {})
        self.assertEqual(status, 200)
        self.assertEqual(len(json.loads(body)['result']['tools']), 3)

    def test_allowed_origin_passes(self):
        status, _ = self.exchange(self.connection(), json.dumps({'jsonrpc': '2.0', 'id': 9, 'method': 'ping'}),
                                  {'Origin': 'http://127.0.0.1'})
        self.assertEqual(status, 200)


if __name__ == '__main__':
    unittest.main()
