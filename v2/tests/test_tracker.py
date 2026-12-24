import json
import os
import secrets
import ssl
import subprocess
import sys
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

from v2.pilot.run_pilot import TestCertificateAuthority as Authority


class KaitenStub(BaseHTTPRequestHandler):
    server: 'TestServer'

    def log_message(self, format: str, *args: object) -> None:
        pass

    def do_POST(self) -> None:
        self.server.calls.append((self.path, self.headers.get('Authorization')))
        self.server.sent.append(json.loads(self.rfile.read(int(self.headers['Content-Length']))))
        self.send_response(self.server.code)
        self.end_headers()
        self.wfile.write(json.dumps({'id': 42, 'card_id': self.server.card['id']}).encode())

    def do_GET(self) -> None:
        self.server.calls.append((self.path, self.headers.get('Authorization')))
        self.send_response(self.server.code)
        self.send_header('Location', '/unexpected')
        self.end_headers()
        self.wfile.write(json.dumps(self.server.card).encode())


class TestServer(ThreadingHTTPServer):
    sent: list[dict[str, str]]
    calls: list[tuple[str, str | None]]
    code: int
    card: dict[str, Any]


class TrackerTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        directory = tempfile.TemporaryDirectory()
        cls.addClassCleanup(directory.cleanup)
        cls.authority = Authority(directory.name).create()
        cls.server = TestServer(('127.0.0.1', 0), KaitenStub)
        cls.addClassCleanup(cls.server.server_close)
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        context.load_cert_chain(cls.authority.server_certificate, cls.authority.server_key)
        cls.server.socket = context.wrap_socket(cls.server.socket, server_side=True)
        thread = threading.Thread(target=cls.server.serve_forever, daemon=True)
        thread.start()
        cls.addClassCleanup(thread.join)
        cls.addClassCleanup(cls.server.shutdown)

    def setUp(self) -> None:
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.config = self.root / 'settings.json'
        self.saved = self.root / 'tracker' / 'kaiten.json'
        self.token = secrets.token_hex(24)
        self.settings = {
            'origin': f'https://localhost:{self.server.server_port}',
            'board_id': 17,
            'cards': {'task-1': 98765},
            'columns': {'21': 'in_progress'},
            'aliases': {'Пример': 'project-1', 'Пример API': 'project-2'},
        }
        self.server.code = 200
        self.server.sent = []
        self.server.calls = []
        self.server.card = {
            'id': 98765, 'board_id': 17, 'column_id': 21, 'archived': False, 'condition': 1,
            'title': 'Пример API: ошибка 500 в Пример',
            'description': 'Иван Иванов #98765, 20 МБ. test@example.invalid https://host.invalid/private',
            'members': [{'full_name': 'Иван Иванов'}], 'files': [{'name': 'private'}],
            'properties': {'secret': self.token},
        }
        self.configure()

    def cli(self, *args: str, ok: bool = True) -> subprocess.CompletedProcess[str]:
        env = dict(os.environ, V2_STATE_DIR=str(self.root), SSL_CERT_FILE=str(self.authority.ca_certificate))
        result = subprocess.run(
            [sys.executable, '-B', '-m', 'v2.host.tracker', *args], cwd=Path(__file__).resolve().parents[2],
            env=env, input=self.token + '\n', text=True, capture_output=True, timeout=10, check=False,
        )
        self.assertNotIn(self.token, result.stdout + result.stderr)
        self.assertEqual(result.returncode, 0 if ok else 1, result.stderr)
        if not ok:
            self.assertEqual(result.stdout, '')
            self.assertNotIn('Traceback', result.stderr)
        return result

    def configure(self, ok: bool = True) -> None:
        self.config.write_text(json.dumps(self.settings))
        self.cli('configure', str(self.config), '--token-fd', '0', ok=ok)

    def summary(self, operation: str, data: dict[str, str], ok: bool = True) -> dict[str, Any]:
        env = dict(os.environ, V2_STATE_DIR=str(self.root), SSL_CERT_FILE=str(self.authority.ca_certificate))
        result = subprocess.run([sys.executable, '-B', '-m', 'v2.host.tracker_comment', operation],
                                cwd=Path(__file__).resolve().parents[2], env=env, input=json.dumps(data),
                                text=True, capture_output=True, timeout=10, check=False)
        self.assertNotIn(self.token, result.stdout + result.stderr)
        self.assertEqual(result.returncode, 0 if ok else 1, result.stderr)
        self.assertNotIn('Traceback', result.stderr)
        return json.loads(result.stdout) if ok else {}

    def test_summary_is_bound_to_view_and_posted_once(self) -> None:
        card = json.loads(self.cli('binding', 'task-1').stdout)
        data = {'alias': 'task-1', 'binding': card['binding'],
                'message': 'repo-01 work-01, repo-02 work-02. Проверил Иван Иванов'}
        preview = self.summary('preview', data)
        self.assertNotIn('Иван', preview['text'])
        self.assertEqual(self.server.sent, [])
        data.update(revision=preview['revision'])
        self.summary('publish', {**data, 'message': 'Другая сводка'}, ok=False)
        self.server.card['title'] = 'Изменена'
        self.summary('publish', data, ok=False)
        self.assertEqual(self.server.sent, [])
        current = self.summary('preview', data)
        data.update(revision=current['revision'])
        self.assertTrue(self.summary('publish', data)['confirmed'])
        self.assertEqual(self.server.calls[-1], ('/api/latest/cards/98765/comments', 'Bearer ' + self.token))
        self.summary('publish', data, ok=False)
        self.assertEqual(self.server.sent, [{'text': current['text']}])
        self.assertIn('repo-02 work-02', current['text'])
        self.assertEqual(self.server.card['column_id'], 21)

    def test_summary_blocks_changed_scope_and_secrets(self) -> None:
        card = json.loads(self.cli('binding', 'task-1').stdout)
        data = {'alias': 'task-1', 'binding': card['binding'], 'message': 'Итог'}
        self.summary('preview', {**data, 'message': self.token}, ok=False)
        self.summary('preview', {**data, 'binding': 'x'}, ok=False)
        self.server.card['board_id'] = 35
        self.summary('preview', data, ok=False)
        self.assertEqual(self.server.sent, [])

    def test_dialog_catalog_and_binding(self) -> None:
        self.assertEqual(json.loads(self.cli('catalog').stdout), ['task-1'])
        self.assertEqual(self.server.calls, [])
        card = json.loads(self.cli('binding', 'task-1').stdout)
        self.assertEqual(card['id'], 'task-1')
        self.assertRegex(card['binding'], r'^[0-9a-f]{64}$')
        self.settings['board_id'] = 18
        self.configure()
        self.cli('binding', 'task-1', ok=False)
        self.server.card['board_id'] = 18
        self.assertNotEqual(card['binding'], json.loads(self.cli('binding', 'task-1').stdout)['binding'])

    def test_preview_reads_only_one_card(self) -> None:
        result = self.cli('preview', 'task-1')
        self.assertEqual(self.server.calls, [('/api/latest/cards/98765', 'Bearer ' + self.token)])
        self.assertEqual(json.loads(result.stdout), {
            'id': 'task-1', 'status': 'in_progress', 'title': 'project-2: ошибка 500 в project-1',
            'description': '[пользователь] #task-1, 20 МБ. [почта] [ссылка]',
        })
        self.assertEqual(self.saved.stat().st_mode & 0o777, 0o600)
        self.assertEqual(self.saved.parent.stat().st_mode & 0o777, 0o700)
        self.assertNotIn('Иван', self.saved.read_text())

    def test_unknown_alias_does_not_contact_kaiten(self) -> None:
        for name in ('task-2', '98765', '../cards/98765'):
            self.assertIn('не разрешена', self.cli('preview', name, ok=False).stderr)
        self.assertFalse(self.server.calls)

    def test_insecure_profile_is_not_used(self) -> None:
        self.saved.chmod(0o644)
        self.cli('preview', 'task-1', ok=False)
        self.saved.rename(self.root / 'moved')
        self.saved.symlink_to(self.root / 'moved')
        self.cli('preview', 'task-1', ok=False)
        self.assertFalse(self.server.calls)

    def test_invalid_configuration_preserves_previous_profile(self) -> None:
        before = self.saved.read_bytes()
        for origin in ('http://localhost', 'https://other.invalid/path', 'https://user@other.invalid'):
            self.settings['origin'] = origin
            self.configure(ok=False)
            self.assertEqual(self.saved.read_bytes(), before)

    def test_out_of_scope_response_is_not_displayed(self) -> None:
        initial = self.server.card
        for changes in ({'id': 45}, {'board_id': 44}, {'column_id': 22}, {'archived': True}, {'condition': 3}):
            with self.subTest(changes=changes):
                self.server.card = dict(initial, **changes)
                self.assertIn('недоступна', self.cli('preview', 'task-1', ok=False).stderr)

    def test_no_redirect_or_error_echo(self) -> None:
        self.server.card = {'error': 'internal ' + self.token}
        for code in (302, 401, 403, 429, 500):
            self.server.code = code
            result = self.cli('preview', 'task-1', ok=False)
            self.assertIn(str(code), result.stderr)
            self.assertNotIn('internal', result.stderr)
        self.assertEqual(len(self.server.calls), 5)

    def test_sensitive_or_unsafe_text_blocks_entire_preview(self) -> None:
        for text in (self.token, 'Bearer ' + secrets.token_hex(12), 'token=private', '\x1b[2J', '\u202e'):
            self.server.card['description'] = text
            self.cli('preview', 'task-1', ok=False)

    def test_missing_description_and_contacts(self) -> None:
        self.server.card.update(description=None, title='@ivan +7 (999) 123-45-67 host.invalid')
        result = json.loads(self.cli('preview', 'task-1').stdout)
        self.assertEqual(result['description'], '')
        self.assertEqual(result['title'], '[пользователь] [телефон] [домен]')

    def test_technical_context_survives_redaction(self) -> None:
        self.settings['cards'] = {'task-1': 500}
        self.configure()
        self.server.card.update(id=500, description='HTTP 500 в cli/menu.go, 20 МБ, карточка #500, 10.1.2.3')
        result = json.loads(self.cli('preview', 'task-1').stdout)
        self.assertEqual(result['description'], 'HTTP 500 в cli/menu.go, 20 МБ, карточка #task-1, [адрес]')

    def test_carriage_return_is_rejected(self) -> None:
        self.server.card['title'] = 'text\rtext'
        self.cli('preview', 'task-1', ok=False)

    def test_oversized_settings_are_rejected(self) -> None:
        self.config.write_text(json.dumps(self.settings) + ' ' * 1048576)
        self.cli('configure', str(self.config), '--token-fd', '0', ok=False)
