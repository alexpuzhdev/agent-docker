"""Общая основа подставных endpoint модели: петлевой HTTP(S)-сервер и сценарий.

FakeJsonServer — сервер на 127.0.0.1 с необязательным TLS; подкласс
реализует authorized(заголовок) и handle(метод, путь, тело) -> (код, объект).
requests — журнал запросов (тело и признак авторизации, без самого
заголовка Authorization).

ScriptedPlanner — детерминированная «модель» пилота. Видит ту же историю,
что и настоящая модель, в формате Ollama (role:tool + tool_name) или
OpenAI (role:tool + tool_call_id) и выбирает следующий шаг по итогам
инструментов. Качество решений настоящих моделей он не моделирует.
"""

import json
import re
import ssl
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from .contract import FALLBACK_PREFIX


class ScriptedPlanner:
    """Сценарий пилота: выбрать сессию, назначить, дождаться, одна доработка."""

    def __init__(self, repeat_first_assign=False):
        self.repeat_first_assign = repeat_first_assign

    @staticmethod
    def goal(messages):
        text = next((message.get('content') or '' for message in messages if message.get('role') == 'user'), '')
        task = re.search(r'^ЗАДАЧА:\s*(.+)$', text, re.MULTILINE)
        revision = re.search(r'^ДОРАБОТКА:\s*(.+)$', text, re.MULTILINE)
        return (task.group(1).strip() if task else text.strip(),
                revision.group(1).strip() if revision else '')

    @staticmethod
    def call_arguments(call):
        arguments = (call.get('function') or {}).get('arguments') or {}
        return json.loads(arguments) if isinstance(arguments, str) else arguments

    @staticmethod
    def events(messages):
        """Результаты инструментов в порядке поступления: (имя, объект)."""
        names_by_id = {}
        found = []
        for message in messages:
            for call in message.get('tool_calls') or []:
                if call.get('id'):
                    names_by_id[call['id']] = call['function']['name']
            if message.get('role') == 'tool':
                name = message.get('tool_name') or names_by_id.get(message.get('tool_call_id'), '')
                found.append((name, json.loads(message['content'])))
            elif message.get('role') == 'user' and (message.get('content') or '').startswith(FALLBACK_PREFIX):
                header, _, body = message['content'].partition('\n')
                found.append((header[len(FALLBACK_PREFIX):].strip(), json.loads(body)))
        return found

    def next_step(self, messages):
        """('call', имя, аргументы) или ('final', текст)."""
        task_text, revision_text = self.goal(messages)
        events = self.events(messages)
        if not events:
            return 'call', 'list_sessions', {}
        name, result = events[-1]
        if name == 'list_sessions':
            wanted = 'tests' if 'тест' in task_text.lower() else 'docs'
            chosen = next((session for session in result['sessions'] if wanted in session['label']),
                          result['sessions'][0])
            return 'call', 'assign_task', {'session_id': chosen['session_id'], 'instructions': task_text}
        if name == 'assign_task':
            if not result.get('ok'):
                return 'final', 'Назначение отклонено сервисом: %s' % result.get('error')
            assigns = [event for event in events if event[0] == 'assign_task']
            if self.repeat_first_assign and len(assigns) == 1:
                return 'call', 'assign_task', self.last_call_arguments(messages, 'assign_task')
            return 'call', 'get_task', {'task_id': result['task']['task_id'], 'wait_seconds': 5}
        if name == 'get_task':
            task = result['task']
            if task['state'] in ('awaiting_approval', 'running'):
                return 'call', 'get_task', {'task_id': task['task_id'], 'wait_seconds': 5}
            if task['state'] != 'completed':
                return 'final', 'Задача завершилась состоянием %s.' % task['state']
            if task['revision_of'] is None and revision_text:
                return 'call', 'assign_task', {'session_id': task['session_id'],
                                               'instructions': 'Доработка: ' + revision_text,
                                               'revision_of': task['task_id']}
            return 'final', 'Готово. Итог сессии: %s' % task['result']
        return 'final', 'Неожиданный результат инструмента %s.' % name

    @classmethod
    def last_call_arguments(cls, messages, tool):
        for message in reversed(messages):
            for call in message.get('tool_calls') or []:
                if call['function']['name'] == tool:
                    return cls.call_arguments(call)
            content = message.get('content') or ''
            if message.get('role') == 'assistant' and content.startswith('{'):
                value = json.loads(content)
                if value.get('action') == tool:
                    return {key: item for key, item in value.items() if key != 'action'}
        return {}


class FakeJsonServer:
    """Петлевой HTTP(S)-сервер с журналом запросов."""

    authenticate_header = 'Basic realm="fake"'

    def __init__(self, certificate=None, private_key=None, host='127.0.0.1', port=0):
        self.requests = []
        self.lock = threading.Lock()
        self.server = ThreadingHTTPServer((host, port), self.handler_class())
        self.server.handle_error = self.client_gone
        self.scheme = 'http'
        if certificate:
            context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
            context.load_cert_chain(certificate, private_key)
            self.server.socket = context.wrap_socket(self.server.socket, server_side=True)
            self.scheme = 'https'
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)

    @property
    def port(self):
        return self.server.server_address[1]

    def url(self, host='127.0.0.1', prefix=''):
        return '%s://%s:%d%s' % (self.scheme, host, self.port, prefix)

    def start(self):
        self.thread.start()
        return self

    def stop(self):
        self.server.shutdown()
        self.server.server_close()

    @staticmethod
    def client_gone(request, client_address):
        """Клиент ушёл по тайм-ауту раньше ответа — для стенда это не ошибка."""
        error = sys.exc_info()[1]
        if not isinstance(error, (BrokenPipeError, ConnectionResetError, TimeoutError)):
            raise error

    def authorized(self, header):
        raise NotImplementedError

    def unauthorized(self, header):
        """Ответ на отказ авторизации: (код, объект)."""
        return 401, {'error': 'unauthorized'}

    def handle(self, method, path, body):
        raise NotImplementedError

    def handler_class(self):
        fake = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, format, *arguments):
                pass

            def reply(self, status, payload):
                encoded = json.dumps(payload, ensure_ascii=False).encode('utf-8')
                self.send_response(status)
                self.send_header('Content-Type', 'application/json; charset=utf-8')
                self.send_header('Content-Length', str(len(encoded)))
                if status == 401:
                    self.send_header('WWW-Authenticate', fake.authenticate_header)
                self.end_headers()
                self.wfile.write(encoded)

            def serve(self, body):
                header = self.headers.get('Authorization')
                authorized = fake.authorized(header)
                with fake.lock:
                    fake.requests.append({'method': self.command, 'path': self.path, 'body': body,
                                          'authorized': authorized})
                if not authorized:
                    return self.reply(*fake.unauthorized(header))
                return self.reply(*fake.handle(self.command, self.path.rstrip('/'), body))

            def do_GET(self):
                self.serve(None)

            def do_POST(self):
                length = int(self.headers.get('Content-Length') or 0)
                try:
                    body = json.loads(self.rfile.read(length) or b'{}')
                except json.JSONDecodeError:
                    return self.reply(400, {'error': 'invalid JSON'})
                self.serve(body)

        return Handler
