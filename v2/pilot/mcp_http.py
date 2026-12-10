"""MCP Streamable HTTP как внешний интерфейс к операциям оркестратора.

Сервер реализует ту часть транспорта Streamable HTTP (ревизии 2025-06-18 и
2025-03-26), которая нужна для tools:

  POST /mcp     — одно сообщение JSON-RPC; ответ application/json;
                  уведомления и ответы клиента получают 202 без тела;
  GET  /mcp     — 405: поток сообщений от сервера не нужен;
  DELETE /mcp   — завершение сессии MCP;
  Mcp-Session-Id        — выдаётся в ответе initialize, дальше обязателен,
                          неизвестный — 404, отсутствующий — 400;
  MCP-Protocol-Version  — если передан, должен быть из поддерживаемых;
  Origin                — если передан, должен быть из белого списка
                          (защита от DNS rebinding), иначе 403;
  Authorization: Bearer — токен определяет принципала. Это пилотная
                          замена OAuth 2.1 из спецификации авторизации MCP.

Операции модели — list_sessions, assign_task, get_task. Подтверждения
оператора через MCP не выставлены: это не инструмент модели.

Сервер слушает только петлевой адрес; внешний доступ к нему — отдельное
решение, требующее настоящей авторизации и TLS на обратном прокси.
"""

import hmac
import json
import threading
import urllib.error
import urllib.request
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from .contract import SchemaViolation, ToolCatalog
from .transport import NoRedirect

SUPPORTED_VERSIONS = ('2025-06-18', '2025-03-26')
REQUEST_LIMIT = 64 * 1024
SERVER_INFO = {'name': 'atrice-orchestrator-pilot', 'version': '0.1.0'}


class McpToolServer:
    """Сервер MCP поверх OrchestratorService."""

    def __init__(self, service, tokens, allowed_origins=(), host='127.0.0.1', port=0):
        if host not in ('127.0.0.1', '::1', 'localhost'):
            raise ValueError('Пилотный MCP-сервер слушает только петлевой адрес.')
        self.service = service
        self.tokens = dict(tokens)  # токен -> принципал
        self.allowed_origins = set(allowed_origins)
        self.catalog = ToolCatalog()
        self.sessions = {}  # Mcp-Session-Id -> принципал
        self.lock = threading.Lock()
        self.server = ThreadingHTTPServer((host, port), self.handler_class())
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)

    @property
    def url(self):
        host, port = self.server.server_address[:2]
        return 'http://%s:%d/mcp' % (host, port)

    def start(self):
        self.thread.start()
        return self

    def stop(self):
        self.server.shutdown()
        self.server.server_close()

    def principal_for(self, authorization):
        scheme, _, token = (authorization or '').partition(' ')
        if scheme.lower() != 'bearer' or not token:
            return None
        for known, principal in self.tokens.items():
            if hmac.compare_digest(known.encode(), token.encode()):
                return principal
        return None

    def call_tool(self, principal, name, arguments):
        try:
            self.catalog.check_call(name, arguments)
        except SchemaViolation as violation:
            return {'ok': False, 'error': 'bad-arguments', 'message': str(violation)}
        if name == 'list_sessions':
            return self.service.list_sessions(principal)
        if name == 'assign_task':
            return self.service.assign_task(principal, arguments['session_id'], arguments['instructions'],
                                            arguments.get('revision_of'))
        return self.service.get_task(principal, arguments['task_id'], arguments.get('wait_seconds', 0))

    def dispatch(self, principal, message):
        """Ответ на запрос JSON-RPC (dict) или None для уведомления."""
        method = message.get('method')
        identifier = message.get('id')
        params = message.get('params')
        if params is None:
            params = {}
        if identifier is None:
            return None
        if method == 'ping':
            return self.result(identifier, {})
        if method == 'tools/list':
            return self.result(identifier, {'tools': self.catalog.mcp_tools()})
        if method == 'tools/call':
            if not isinstance(params, dict):
                return self.error(identifier, -32602, 'params должен быть объектом.')
            name = params.get('name')
            arguments = params.get('arguments') or {}
            if not isinstance(name, str) or not isinstance(arguments, dict):
                return self.error(identifier, -32602, 'Нужны name и arguments.')
            if name not in self.catalog.schemas:
                return self.error(identifier, -32602, 'Неизвестный инструмент: %s' % name)
            try:
                outcome = self.call_tool(principal, name, arguments)
            except Exception:  # сбой сервиса — ответ JSON-RPC, а не оборванное соединение
                return self.error(identifier, -32603, 'Внутренняя ошибка сервиса.')
            return self.result(identifier, {
                'content': [{'type': 'text', 'text': json.dumps(outcome, ensure_ascii=False)}],
                'structuredContent': outcome,
                'isError': not outcome.get('ok', False)})
        return self.error(identifier, -32601, 'Метод не поддерживается: %s' % method)

    @staticmethod
    def result(identifier, value):
        return {'jsonrpc': '2.0', 'id': identifier, 'result': value}

    @staticmethod
    def error(identifier, code, message):
        return {'jsonrpc': '2.0', 'id': identifier, 'error': {'code': code, 'message': message}}

    def handler_class(self):
        mcp = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = 'HTTP/1.1'

            def log_message(self, format, *arguments):
                pass

            def send(self, status, payload=None, headers=None):
                body = b'' if payload is None else json.dumps(payload, ensure_ascii=False).encode('utf-8')
                if status >= 400:
                    # Тело запроса при отказе может остаться непрочитанным: соединение
                    # закрывается, чтобы остаток не прочитался как следующий запрос.
                    self.close_connection = True
                self.send_response(status)
                if status >= 400:
                    self.send_header('Connection', 'close')
                for name, value in (headers or {}).items():
                    self.send_header(name, value)
                if payload is not None:
                    self.send_header('Content-Type', 'application/json; charset=utf-8')
                self.send_header('Content-Length', str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def gate(self):
                """Общие проверки: путь, Origin, токен. Принципал или None (ответ уже отправлен)."""
                if self.path != '/mcp':
                    self.send(404, {'error': 'not found'})
                    return None
                origin = self.headers.get('Origin')
                if origin is not None and origin not in mcp.allowed_origins:
                    self.send(403, {'error': 'origin not allowed'})
                    return None
                principal = mcp.principal_for(self.headers.get('Authorization'))
                if principal is None:
                    self.send(401, {'error': 'unauthorized'}, {'WWW-Authenticate': 'Bearer'})
                    return None
                version = self.headers.get('MCP-Protocol-Version')
                if version is not None and version not in SUPPORTED_VERSIONS:
                    self.send(400, {'error': 'unsupported protocol version'})
                    return None
                return principal

            def session_principal(self, principal):
                session_id = self.headers.get('Mcp-Session-Id')
                if not session_id:
                    self.send(400, {'error': 'Mcp-Session-Id required'})
                    return None
                with mcp.lock:
                    owner = mcp.sessions.get(session_id)
                if owner is None or owner != principal:
                    self.send(404, {'error': 'unknown session'})
                    return None
                return session_id

            def do_GET(self):
                if self.gate() is not None:
                    self.send(405, None, {'Allow': 'POST, DELETE'})

            def do_DELETE(self):
                principal = self.gate()
                if principal is None:
                    return
                session_id = self.session_principal(principal)
                if session_id is None:
                    return
                with mcp.lock:
                    mcp.sessions.pop(session_id, None)
                self.send(200)

            def do_POST(self):
                principal = self.gate()
                if principal is None:
                    return
                accept = self.headers.get('Accept', '')
                if 'application/json' not in accept and '*/*' not in accept:
                    return self.send(406, {'error': 'Accept must include application/json'})
                try:
                    length = int(self.headers.get('Content-Length') or 0)
                except ValueError:
                    length = -1
                if length < 0:
                    return self.send(400, {'error': 'bad Content-Length'})
                if length > REQUEST_LIMIT:
                    return self.send(413, {'error': 'request too large'})
                try:
                    message = json.loads(self.rfile.read(length))
                except (json.JSONDecodeError, UnicodeDecodeError):
                    return self.send(400, mcp.error(None, -32700, 'Parse error'))
                if not isinstance(message, dict) or message.get('jsonrpc') != '2.0':
                    # Пакеты JSON-RPC из массива с ревизии 2025-06-18 не поддерживаются.
                    return self.send(400, mcp.error(None, -32600, 'Invalid Request'))
                if message.get('method') == 'initialize':
                    return self.initialize(principal, message)
                if self.session_principal(principal) is None:
                    return
                if 'method' not in message:
                    return self.send(202)  # ответ клиента на наш запрос: у сервера их нет
                reply = mcp.dispatch(principal, message)
                if reply is None:
                    return self.send(202)
                self.send(200, reply)

            def initialize(self, principal, message):
                requested = (message.get('params') or {}).get('protocolVersion')
                version = requested if requested in SUPPORTED_VERSIONS else SUPPORTED_VERSIONS[0]
                session_id = uuid.uuid4().hex
                with mcp.lock:
                    mcp.sessions[session_id] = principal
                self.send(200, mcp.result(message.get('id'), {
                    'protocolVersion': version,
                    'capabilities': {'tools': {'listChanged': False}},
                    'serverInfo': SERVER_INFO,
                    'instructions': 'Операции оркестратора. Подтверждения выполняет оператор вне MCP.'}),
                    {'Mcp-Session-Id': session_id})

        return Handler


class McpError(Exception):
    pass


class McpToolClient:
    """Клиент Streamable HTTP: initialize, tools/list, tools/call.

    Ответ сервера может прийти как application/json или как text/event-stream;
    из потока берётся сообщение с нужным id.
    """

    def __init__(self, url, token, timeout=60):
        self.url = url
        self.token = token
        self.timeout = timeout
        self.session_id = None
        self.protocol_version = None
        self.next_id = 0
        # Без перенаправлений: иначе Bearer-токен ушёл бы по новому адресу.
        self.opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), NoRedirect())

    def post(self, message):
        headers = {'Content-Type': 'application/json', 'Accept': 'application/json, text/event-stream',
                   'Authorization': 'Bearer ' + self.token}
        if self.session_id:
            headers['Mcp-Session-Id'] = self.session_id
        if self.protocol_version:
            headers['MCP-Protocol-Version'] = self.protocol_version
        request = urllib.request.Request(self.url, data=json.dumps(message).encode('utf-8'),
                                         headers=headers, method='POST')
        try:
            with self.opener.open(request, timeout=self.timeout) as response:
                kind = response.headers.get('Content-Type', '')
                session_id = response.headers.get('Mcp-Session-Id')
                body = response.read()
        except urllib.error.HTTPError as error:
            raise McpError('HTTP %d от MCP-сервера' % error.code) from None
        if session_id:
            self.session_id = session_id
        if not body:
            return None
        if kind.startswith('text/event-stream'):
            return self.from_event_stream(body, message.get('id'))
        return json.loads(body)

    @staticmethod
    def from_event_stream(body, identifier):
        for block in body.decode('utf-8').split('\n\n'):
            data = '\n'.join(line[5:].lstrip() for line in block.splitlines() if line.startswith('data:'))
            if data:
                parsed = json.loads(data)
                if parsed.get('id') == identifier:
                    return parsed
        raise McpError('В потоке нет ответа на запрос %s' % identifier)

    def request(self, method, params=None):
        self.next_id += 1
        reply = self.post({'jsonrpc': '2.0', 'id': self.next_id, 'method': method, 'params': params or {}})
        if reply is None or 'error' in reply:
            raise McpError('Ошибка %s: %s' % (method, (reply or {}).get('error')))
        return reply['result']

    def initialize(self):
        result = self.request('initialize', {'protocolVersion': SUPPORTED_VERSIONS[0], 'capabilities': {},
                                             'clientInfo': {'name': 'atrice-orchestrator-loop', 'version': '0.1.0'}})
        if result.get('protocolVersion') not in SUPPORTED_VERSIONS:
            raise McpError('Сервер предложил неподдерживаемую версию %s' % result.get('protocolVersion'))
        self.protocol_version = result['protocolVersion']
        self.post({'jsonrpc': '2.0', 'method': 'notifications/initialized'})
        return result

    def list_tools(self):
        return self.request('tools/list')['tools']

    def call(self, name, arguments):
        """Интерфейс шлюза инструментов для цикла оркестратора."""
        result = self.request('tools/call', {'name': name, 'arguments': arguments})
        if 'structuredContent' in result:
            return result['structuredContent']
        return json.loads(result['content'][0]['text'])

    def close(self):
        if not self.session_id:
            return
        request = urllib.request.Request(self.url, method='DELETE', headers={
            'Authorization': 'Bearer ' + self.token, 'Mcp-Session-Id': self.session_id,
            'MCP-Protocol-Version': self.protocol_version or SUPPORTED_VERSIONS[0]})
        try:
            self.opener.open(request, timeout=self.timeout).close()
        except urllib.error.HTTPError:
            pass
        self.session_id = None
