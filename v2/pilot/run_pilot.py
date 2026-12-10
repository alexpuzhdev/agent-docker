"""Запуск пилота. Из каталога v2:

  python3 -m pilot.run_pilot probe [--settings FILE] [--provider litellm|ollama] --base-url URL ...
      Проверка endpoint модели без сессий.
      LiteLLM: /v1/models (если доступен ключу), простой chat, полный цикл
      tools (tool_calls -> role:tool с тем же tool_call_id -> следующий шаг
      модели), структурированный ответ json_schema / json_object.
      Ollama: /api/tags, /api/chat, tools с возвратом итога, format по схеме.

  python3 -m pilot.run_pilot demo [--settings FILE] [--provider ...] [--base-url URL ...]
      Сценарий пилота: выбор одной из двух тестовых сессий, назначение,
      итог, одна доработка. Без --base-url поднимается подставной endpoint
      выбранного провайдера. Сессии всегда подставные (FakeWorkerPool):
      запись в управляемые сессии atrice пилотом не выполняется.

Провайдер по умолчанию — litellm (основной), ollama — запасной.
Настройки — файл JSON без секретов (provider_settings.ProviderSettings) и
аргументы, которые его перекрывают. Секреты — только файл 0600
(--api-key-file / --credentials-file) или окружение (LITELLM_PILOT_API_KEY;
OLLAMA_PILOT_USER / OLLAMA_PILOT_PASSWORD). В аргументах они не принимаются.
"""

import argparse
import json
import os
import secrets
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path

from .chat_providers import LiteLLMChatProvider, OllamaChatProvider
from .contract import ACTION_SCHEMA, ActionParser, SchemaViolation
from .fake_litellm import FakeLiteLLM
from .fake_litellm import MODELS as FAKE_LITELLM_MODELS
from .fake_ollama import FakeOllama
from .litellm_client import ApiKey, LiteLLMEndpoint
from .mcp_http import McpToolClient, McpToolServer
from .ollama_client import BasicCredentials, OllamaEndpoint
from .orchestrator import OrchestratorLoop, RunReport
from .provider_settings import PROVIDERS, ProviderSettings, SettingsError
from .transport import ProviderError, StructuredOutputUnsupported, ToolsUnsupported
from .service import (AccessPolicy, ApprovalGate, AuditLog, FakeWorkerPool, OrchestratorService,
                      SensitiveText, ServiceRefusal)

PRINCIPAL = 'orchestrator-pilot'
DEFAULT_TASK = 'Добавь модульный тест на разбор пустого списка сессий.'
DEFAULT_REVISION = 'Добавь в тест проверку сообщения об ошибке.'


class TestCertificateAuthority:
    """Временный УЦ и серверный сертификат для подставного HTTPS (только стенд)."""

    def __init__(self, directory, hostname='localhost'):
        self.directory = Path(directory)
        self.ca_certificate = self.directory / 'ca.pem'
        self.server_certificate = self.directory / 'server.pem'
        self.server_key = self.directory / 'server.key'
        self.hostname = hostname

    def create(self):
        ca_key = self.directory / 'ca.key'
        request = self.directory / 'server.csr'
        extensions = self.directory / 'server.ext'
        extensions.write_text('subjectAltName=DNS:%s\nextendedKeyUsage=serverAuth\n'
                              'keyUsage=critical,digitalSignature,keyEncipherment\n'
                              'authorityKeyIdentifier=keyid\n' % self.hostname)
        quiet = {'check': True, 'stdout': subprocess.DEVNULL, 'stderr': subprocess.DEVNULL}
        subprocess.run(['openssl', 'req', '-x509', '-newkey', 'rsa:2048', '-nodes', '-days', '1',
                        '-keyout', str(ca_key), '-out', str(self.ca_certificate),
                        '-subj', '/CN=atrice pilot test CA',
                        '-addext', 'basicConstraints=critical,CA:TRUE',
                        '-addext', 'keyUsage=critical,keyCertSign,cRLSign'], **quiet)
        subprocess.run(['openssl', 'req', '-newkey', 'rsa:2048', '-nodes', '-keyout', str(self.server_key),
                        '-out', str(request), '-subj', '/CN=%s' % self.hostname], **quiet)
        subprocess.run(['openssl', 'x509', '-req', '-in', str(request), '-CA', str(self.ca_certificate),
                        '-CAkey', str(ca_key), '-CAcreateserial', '-days', '1', '-out',
                        str(self.server_certificate), '-extfile', str(extensions)], **quiet)
        return self


class OperatorConsole:
    """Подтверждения оператора в терминале: модель их дать не может."""

    def __init__(self, service, operator, decide=None):
        self.service = service
        self.operator = operator
        self.decide = decide or self.ask
        self.stopped = threading.Event()
        self.thread = threading.Thread(target=self.loop, daemon=True)

    def ask(self, task):
        # Текст уже проверен сервисом (TerminalSafeText): ни \r, ни
        # переключателей направления в нём нет, и печать его не подменит.
        labels = {session.id: session.label for session in self.service.directory.list_sessions()}
        revision = ', доработка задачи %s' % task['revision_of'][:8] if task['revision_of'] else ''
        answer = input('\n[оператор] Назначить задачу %s в сессию %s (%s)%s?\n--- текст задачи ---\n%s\n'
                       '--- конец ---\n  y/n: ' % (task['task_id'][:8], labels.get(task['session_id'], '?'),
                                                    task['session_id'], revision, task['instructions']))
        return answer.strip().lower() in ('y', 'yes', 'д', 'да')

    def loop(self):
        while not self.stopped.is_set():
            for task in self.service.pending_approvals():
                try:
                    if self.decide(task):
                        self.service.approve(self.operator, task['task_id'])
                    else:
                        self.service.reject(self.operator, task['task_id'])
                except ServiceRefusal as refusal:
                    print('[оператор] %s' % refusal.message, file=sys.stderr)
                except EOFError:
                    print('[оператор] ввод закрыт, подтверждения остановлены', file=sys.stderr)
                    return
            self.stopped.wait(0.1)

    def start(self):
        self.thread.start()
        return self

    def stop(self):
        self.stopped.set()


class PilotScenarioCheck:
    """Проверка итога сценария по состоянию сервиса, а не по словам модели."""

    def __init__(self, service, workers, provider, expected_label, model_requests=None, mcp_fragments=()):
        self.service = service
        self.workers = workers
        self.provider = provider
        self.expected_label = expected_label
        # Журнал запросов к модели есть только у подставного endpoint.
        self.model_requests = model_requests
        self.mcp_fragments = [fragment for fragment in mcp_fragments if fragment]

    def leaked_to_workers(self):
        fragments = [fragment.lower() for fragment in self.provider.sensitive_fragments() if len(fragment) >= 4]
        return [delivery['task_id'] for delivery in self.workers.delivered
                if any(fragment in (delivery['payload'] + json.dumps(delivery['environment'])).lower()
                       for fragment in fragments)
                or any(name.startswith(('OLLAMA', 'LITELLM')) for name in delivery['environment'])]

    def model_saw_mcp(self):
        """Модель получила адрес/токен MCP или инструмент не типа function."""
        for request in self.model_requests or []:
            body = json.dumps(request['body'] or {}, ensure_ascii=False)
            if any(fragment in body for fragment in self.mcp_fragments):
                return True
            if any(tool.get('type') != 'function' for tool in (request['body'] or {}).get('tools') or []):
                return True
        return False

    def verdict(self):
        tasks = list(self.service.tasks.values())
        originals = [task for task in tasks if task.revision_of is None]
        revisions = [task for task in tasks if task.revision_of is not None]
        labels = {session.id: session.label for session in self.workers.list_sessions()}
        checks = {
            'one_original_task': len(originals) == 1,
            'one_revision': len(revisions) == 1,
            'revision_of_original': bool(originals and revisions and revisions[0].revision_of == originals[0].id),
            'same_session': bool(originals and revisions and originals[0].session_id == revisions[0].session_id),
            'expected_session': bool(originals and labels.get(originals[0].session_id) == self.expected_label),
            'all_completed': bool(tasks) and all(task.state == 'completed' for task in tasks),
            'workers_without_model_access': not self.leaked_to_workers(),
            'audit_chain_intact': self.service.audit.verify(),
        }
        if self.model_requests is not None:
            checks['model_without_mcp_access'] = not self.model_saw_mcp()
        return all(checks.values()), checks


class PilotCommand:
    """Командная строка пилота: demo и probe."""

    @staticmethod
    def build_service(model_access, workers, audit, preapproved):
        """Сервис пилота. Всё, что сервис не должен пропустить рабочим, — из провайдера модели."""
        sessions = {session.id for session in workers.list_sessions()}
        return OrchestratorService(
            directory=workers, workers=workers, policy=AccessPolicy({PRINCIPAL: sessions}),
            approvals=ApprovalGate(preapproved_sessions=sessions if preapproved else ()), audit=audit,
            sensitive=SensitiveText(model_access.sensitive_fragments()))

    @staticmethod
    def say(event, detail):
        print('  [%s] %s' % (event, detail), flush=True)

    @staticmethod
    def settings_from(arguments):
        """Настройки: файл --settings, поверх — аргументы командной строки."""
        settings = ProviderSettings.from_file(arguments.settings) if arguments.settings else ProviderSettings()
        overrides = {'provider': arguments.provider, 'base_url': arguments.base_url, 'model': arguments.model,
                     'api_key_file': arguments.api_key_file, 'api_key_env': arguments.api_key_env,
                     'credentials_file': arguments.credentials_file, 'ca_file': arguments.ca_file,
                     'structured_output': arguments.structured_output, 'context_tokens': arguments.num_ctx,
                     'timeout': arguments.timeout}
        if arguments.ollama_url:
            # Прежний флаг первой версии пилота.
            overrides.update(base_url=arguments.ollama_url, provider=arguments.provider or 'ollama')
        return settings.merged(overrides)

    @staticmethod
    def command_demo(arguments):
        workspace = Path(tempfile.mkdtemp(prefix='atrice-pilot-'))
        settings = PilotCommand.settings_from(arguments)
        stand = None
        if settings.base_url:
            provider = settings.build_provider()
        else:
            stand = FakeModelStand(settings.provider, arguments.fake_mode, arguments.fake_tls, workspace)
            provider = stand.chat_provider(settings.model)
            if settings.provider == 'litellm':
                provider.structured = settings.structured_output
            print('Подставной %s: %s (режим %s)' % (settings.provider, stand.url, arguments.fake_mode))
        print('Провайдер %s, модель %s' % (provider.name, provider.model))

        workers = FakeWorkerPool()
        audit = AuditLog(arguments.audit or workspace / 'audit.jsonl')
        service = PilotCommand.build_service(provider, workers, audit, preapproved=(arguments.approve == 'preapproved'))
        console = OperatorConsole(service, 'operator').start() if arguments.approve == 'prompt' else None
        token = secrets.token_urlsafe(24)
        mcp = McpToolServer(service, {token: PRINCIPAL}).start()
        # Модель (LiteLLM или Ollama) не должна получить ни адреса, ни токена MCP Atrice.
        provider.forbid_in_requests([mcp.url, token])
        client = McpToolClient(mcp.url, token)
        initialized = client.initialize()
        print('MCP Streamable HTTP: %s, протокол %s, инструменты: %s' % (
            mcp.url, initialized['protocolVersion'], ', '.join(tool['name'] for tool in client.list_tools())))

        loop = OrchestratorLoop(provider, client, mode=arguments.mode, loosen_format=arguments.loosen_format,
                                observer=PilotCommand.say)
        started = time.monotonic()
        try:
            report = loop.run(arguments.task, arguments.revision)
        except ProviderError as error:
            # Отказ модели (401, сеть, TLS) — итог запуска, а не трассировка.
            # Текст ошибки уже очищен от секретов транспортом.
            report = RunReport(mode=arguments.mode, stopped='provider-error %s: %s' % (error.status, error.message))
        finally:
            client.close()
            workers.close()
            if console:
                console.stop()
            mcp.stop()
            if stand:
                stand.stop()
        passed, checks = PilotScenarioCheck(service, workers, provider, arguments.expect_session,
                                            model_requests=stand.fake.requests if stand else None,
                                            mcp_fragments=[mcp.url, token]).verdict()
        print(json.dumps({'passed': passed, 'provider': provider.name, 'model': provider.model, 'mode': report.mode,
                          'deviations': report.deviations, 'stopped': report.stopped or None,
                          'model_turns': report.model_turns, 'seconds': round(time.monotonic() - started, 1),
                          'checks': checks, 'final': report.final, 'audit': str(audit.path)},
                         ensure_ascii=False, indent=2))
        return 0 if passed else 1

    @staticmethod
    def command_probe(arguments):
        settings = PilotCommand.settings_from(arguments)
        provider = settings.build_provider()
        print('Проверка %s (%s), модель %s' % (provider.endpoint.host, provider.name, provider.model))
        probe_class = LiteLLMProbe if provider.name == 'litellm' else OllamaProbe
        probe = probe_class(provider.endpoint, provider.model)
        passed = probe.run()
        print(json.dumps({'provider': provider.name, 'model': provider.model, 'passed': passed,
                          'results': probe.results}, ensure_ascii=False, indent=2))
        return 0 if passed else 1

    @staticmethod
    def parser():
        root = argparse.ArgumentParser(prog='python3 -m pilot.run_pilot')
        commands = root.add_subparsers(dest='command', required=True)
        for name in ('probe', 'demo'):
            command = commands.add_parser(name)
            command.add_argument('--settings', help='файл настроек JSON без секретов')
            command.add_argument('--provider', choices=PROVIDERS, help='litellm (основной) или ollama (запасной)')
            command.add_argument('--base-url', help='LiteLLM: https://host[/префикс]/v1; Ollama: apiBase')
            command.add_argument('--ollama-url', help=argparse.SUPPRESS)
            command.add_argument('--model', help='имя модели (для LiteLLM — имя в LiteLLM)')
            command.add_argument('--api-key-file', help='LiteLLM: файл с ключом, chmod 600')
            command.add_argument('--api-key-env', help='LiteLLM: переменная окружения с ключом')
            command.add_argument('--credentials-file', help='Ollama: файл user:password, chmod 600')
            command.add_argument('--ca-file', help='доверенная цепочка УЦ в PEM, если её нет в системе')
            command.add_argument('--structured-output', choices=('json_schema', 'json_object', 'prompt'),
                                 help='LiteLLM: с какого вида структурированного ответа начинать')
            command.add_argument('--num-ctx', type=int, help='Ollama: options.num_ctx')
            command.add_argument('--timeout', type=int, help='тайм-аут запроса к модели, с')
        demo = commands.choices['demo']
        demo.add_argument('--mode', choices=('auto', 'tools', 'schema'), default='auto')
        demo.add_argument('--fake-mode', default='tools',
                          choices=('tools', 'no-tools', 'text-tool-calls', 'repeat-assign', 'no-tools-json-object',
                                   'no-tools-no-structured', 'models-forbidden', 'schema-via-tools',
                                   'parallel-calls'),
                          help='поведение подставного endpoint (после repeat-assign — только litellm)')
        demo.add_argument('--fake-tls', action='store_true', help='подставной endpoint по HTTPS с временным УЦ')
        demo.add_argument('--approve', choices=('preapproved', 'prompt'), default='prompt',
                          help='preapproved — оператор заранее одобряет две тестовые сессии')
        demo.add_argument('--loosen-format', action='store_true',
                          help='схема без pattern/maxLength для модели, проверка ответа остаётся полной')
        demo.add_argument('--task', default=DEFAULT_TASK)
        demo.add_argument('--revision', default=DEFAULT_REVISION)
        demo.add_argument('--expect-session', default='pilot-tests', choices=('pilot-docs', 'pilot-tests'))
        demo.add_argument('--audit', help='путь журнала аудита (по умолчанию во временном каталоге)')
        return root

    @staticmethod
    def run(argv=None):
        arguments = PilotCommand.parser().parse_args(argv)
        try:
            if arguments.command == 'probe':
                return PilotCommand.command_probe(arguments)
            return PilotCommand.command_demo(arguments)
        except (SettingsError, PermissionError, FileNotFoundError) as problem:
            print('Ошибка настроек: %s' % problem, file=sys.stderr)
            return 2


class FakeModelStand:
    """Подставной endpoint выбранного провайдера со случайным секретом на время запуска."""

    def __init__(self, provider, mode, tls, workspace):
        self.provider_name = provider
        self.mode = mode
        options = {'mode': mode}
        self.host, self.ca_file = '127.0.0.1', None
        if tls:
            authority = TestCertificateAuthority(workspace).create()
            options.update(certificate=str(authority.server_certificate), private_key=str(authority.server_key))
            self.host, self.ca_file = 'localhost', str(authority.ca_certificate)
        self.secret = secrets.token_urlsafe(16)
        if provider == 'litellm':
            self.fake = FakeLiteLLM(api_key='sk-' + self.secret, **options).start()
            self.url = self.fake.url(host=self.host, prefix='/litellm/v1')
        else:
            self.fake = FakeOllama(password=self.secret, **options).start()
            self.url = self.fake.url(host=self.host, prefix='/ollama')

    def chat_provider(self, model=''):
        if self.provider_name == 'litellm':
            endpoint = LiteLLMEndpoint(self.url, ApiKey('sk-' + self.secret), ca_file=self.ca_file,
                                       allow_loopback_http=True)
            return LiteLLMChatProvider(endpoint, model or FAKE_LITELLM_MODELS[0])
        endpoint = OllamaEndpoint(self.url, BasicCredentials('pilot', self.secret), ca_file=self.ca_file,
                                  allow_loopback_http=True)
        return OllamaChatProvider(endpoint, model or 'qwen2.5-coder:32b')

    def stop(self):
        self.fake.stop()


class ProbeRecorder:
    """Результаты проверок endpoint: ok (True/False/None — не применимо) и описание."""

    MARKER_TOOL = {'type': 'function', 'function': {
        'name': 'get_pilot_marker',
        'description': 'Вернуть проверочный маркер пилота. Вызови без аргументов.',
        'parameters': {'type': 'object', 'properties': {}, 'additionalProperties': False}}}
    MARKER_REQUEST = 'Вызови инструмент get_pilot_marker и перескажи маркер дословно.'
    SCHEMA_REQUEST = 'Верни JSON-объект с action="list_sessions" и без других полей.'

    def __init__(self, endpoint, model):
        self.endpoint = endpoint
        self.model = model
        self.results = {}

    def record(self, name, function):
        started = time.monotonic()
        try:
            ok, detail = function()
        except ToolsUnsupported as refusal:
            ok, detail = False, 'tools не поддерживаются: %s' % refusal.message
        except ProviderError as error:
            ok, detail = False, 'ошибка %s: %s' % (error.status, error.message)
        self.results[name] = {'ok': ok, 'detail': detail, 'seconds': round(time.monotonic() - started, 1)}
        label = {True: 'OK ', False: 'НЕТ', None: '—  '}[ok]
        print('  %-22s %s  %s' % (name, label, detail), flush=True)
        return ok

    @staticmethod
    def parsed_action(content):
        try:
            action, _ = ActionParser().parse(json.loads(OrchestratorLoop.unfenced(content)))
        except (json.JSONDecodeError, SchemaViolation) as problem:
            return None, 'ответ не прошёл схему: %s' % problem
        return action, None

    def verdict(self, essential, usable):
        results = self.results
        return all(results.get(name, {}).get('ok') for name in essential) and \
            any(results.get(name, {}).get('ok') for name in usable)


class OllamaProbe(ProbeRecorder):
    """Ollama: /api/tags, /api/chat, tools + role:tool c tool_name, format."""

    def tags(self):
        names = self.endpoint.tags()
        return self.model in names, 'модели: %s' % ', '.join(names)

    def plain_chat(self):
        reply = self.endpoint.chat(self.model, [{'role': 'user', 'content': 'Ответь одним словом: готов.'}])
        content = (reply.get('message') or {}).get('content', '')
        return bool(content.strip()), 'ответ %d символов, done_reason=%s' % (len(content), reply.get('done_reason'))

    def tool_roundtrip(self):
        marker = secrets.token_hex(4)
        messages = [{'role': 'user', 'content': self.MARKER_REQUEST}]
        first = self.endpoint.chat(self.model, messages, tools=[self.MARKER_TOOL])
        message = first.get('message') or {}
        calls = message.get('tool_calls') or []
        if not calls:
            looks_textual = OrchestratorLoop.looks_like_tool_call(message.get('content', ''))
            return False, ('вызов пришёл текстом в content, а не tool_calls' if looks_textual
                           else 'модель не вызвала инструмент')
        if calls[0].get('function', {}).get('name') != 'get_pilot_marker':
            return False, 'вызван неизвестный инструмент'
        messages += [{'role': 'assistant', 'content': message.get('content', ''), 'tool_calls': calls},
                     {'role': 'tool', 'tool_name': 'get_pilot_marker', 'content': json.dumps({'marker': marker})}]
        second = self.endpoint.chat(self.model, messages, tools=[self.MARKER_TOOL])
        answer = (second.get('message') or {}).get('content', '')
        return marker in answer, 'tool_calls получены; маркер %s в ответе после role:tool' % (
            'есть' if marker in answer else 'НЕ найден')

    def schema_turn(self):
        reply = self.endpoint.chat(self.model, [{'role': 'user', 'content': self.SCHEMA_REQUEST}],
                                   response_format=ACTION_SCHEMA)
        action, problem = self.parsed_action((reply.get('message') or {}).get('content', ''))
        if problem:
            return False, problem
        return action == 'list_sessions', 'format по схеме, action=%s' % action

    def run(self):
        if not self.record('api_tags', self.tags):
            return False
        self.record('api_chat', self.plain_chat)
        self.record('tools_roundtrip', self.tool_roundtrip)
        self.record('schema_fallback', self.schema_turn)
        return self.verdict(('api_tags', 'api_chat'), ('tools_roundtrip', 'schema_fallback'))


class LiteLLMProbe(ProbeRecorder):
    """LiteLLM: /v1/models, chat, tools + role:tool с тем же tool_call_id, response_format."""

    def models(self):
        try:
            names = self.endpoint.models()
        except ProviderError as error:
            if error.status in (403, 404):
                return None, '/v1/models недоступен ключу (%s) — не обязателен' % error.status
            raise
        if self.model in names:
            return True, 'модели ключа: %s' % ', '.join(names)
        return False, 'модели %s нет среди доступных ключу: %s' % (self.model, ', '.join(names))

    @staticmethod
    def message(reply):
        choices = reply.get('choices') or [{}]
        return (choices[0] if isinstance(choices[0], dict) else {}).get('message') or {}, \
            (choices[0] if isinstance(choices[0], dict) else {}).get('finish_reason')

    def plain_chat(self):
        reply = self.endpoint.chat_completions(self.model, [{'role': 'user', 'content': 'Ответь одним словом: готов.'}])
        message, finish = self.message(reply)
        content = message.get('content') or ''
        return bool(content.strip()), 'ответ %d символов, finish_reason=%s, model=%s' % (
            len(content), finish, reply.get('model'))

    def tool_roundtrip(self):
        marker = secrets.token_hex(4)
        messages = [{'role': 'user', 'content': self.MARKER_REQUEST}]
        message, finish = self.message(self.endpoint.chat_completions(self.model, messages, tools=[self.MARKER_TOOL]))
        calls = message.get('tool_calls') or []
        if not calls:
            looks_textual = OrchestratorLoop.looks_like_tool_call(message.get('content'))
            return False, ('вызов пришёл текстом в content, а не tool_calls' if looks_textual
                           else 'модель не вызвала инструмент (finish_reason=%s)' % finish)
        call = calls[0]
        if (call.get('function') or {}).get('name') != 'get_pilot_marker':
            return False, 'вызван неизвестный инструмент'
        if not call.get('id'):
            return False, 'у tool_call нет id: ответ role:tool не к чему привязать'
        arguments = (call.get('function') or {}).get('arguments')
        if not isinstance(arguments, str):
            return False, 'arguments пришли не строкой JSON (%s)' % type(arguments).__name__
        # Ответ role:tool нужен на каждый вызов хода, иначе строгий сервер отклонит историю.
        messages.append({'role': 'assistant', 'content': message.get('content'), 'tool_calls': calls})
        for each in calls:
            known = (each.get('function') or {}).get('name') == 'get_pilot_marker'
            messages.append({'role': 'tool', 'tool_call_id': each.get('id'),
                             'content': json.dumps({'marker': marker} if known else {'error': 'unknown-tool'})})
        second, _ = self.message(self.endpoint.chat_completions(self.model, messages, tools=[self.MARKER_TOOL]))
        answer = second.get('content') or ''
        return marker in answer, 'tool_calls: %d, id=%s; role:tool с теми же id принят; маркер %s в следующем ответе' % (
            len(calls), call['id'][:16], 'есть' if marker in answer else 'НЕ найден')

    def structured(self):
        problems = []
        for mode in ('json_schema', 'json_object'):
            try:
                reply = self.endpoint.chat_completions(
                    self.model, [{'role': 'user', 'content': self.SCHEMA_REQUEST}],
                    response_format=LiteLLMChatProvider.response_format(mode, ACTION_SCHEMA))
            except StructuredOutputUnsupported as refusal:
                problems.append('%s не поддерживается: %s' % (mode, refusal.message[:120]))
                continue
            action, problem = self.parsed_action(self.message(reply)[0].get('content') or '')
            if problem:
                problems.append('%s: %s' % (mode, problem))
                continue
            return action == 'list_sessions', 'response_format=%s, action=%s%s' % (
                mode, action, ('; до этого: ' + '; '.join(problems)) if problems else '')
        return False, '; '.join(problems)

    def run(self):
        self.record('v1_models', self.models)
        if not self.record('chat', self.plain_chat):
            return False
        self.record('tools_roundtrip', self.tool_roundtrip)
        self.record('structured_fallback', self.structured)
        return self.verdict(('chat',), ('tools_roundtrip', 'structured_fallback'))


# Прежнее имя сборки сервиса (его импортируют тесты).
build_service = PilotCommand.build_service


# Прежнее имя точки входа: run_pilot.main(argv) вызывают тесты пилота.
main = PilotCommand.run


if __name__ == '__main__':
    sys.exit(PilotCommand.run())
