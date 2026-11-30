"""Подставной endpoint Ollama для пилота.

Повторяет ту часть протокола, на которую опирается оркестратор:
  GET  /api/tags  — список моделей;
  POST /api/chat  — stream:false, tools и message.tool_calls, сообщения
                    role:"tool" с tool_name, format с JSON Schema;
  HTTP Basic      — 401 без верной пары;
  TLS             — по желанию, с сертификатом из переданной цепочки.

Режимы модели (mode):
  tools            — отвечает структурированными tool_calls, как Ollama
                     с шаблоном, поддерживающим инструменты;
  no-tools         — запрос с tools получает 400 "does not support tools",
                     как сборка или модель без поддержки инструментов;
  text-tool-calls  — tools принимаются, но вызов приходит текстом JSON в
                     content без tool_calls (известное поведение
                     qwen2.5-coder при неподходящем шаблоне);
  repeat-assign    — как tools, но первое назначение модель шлёт дважды:
                     проверка защиты от повтора на стороне сервиса.

«Модель» здесь — детерминированный сценарий (ScriptedPlanner): он видит ту
же историю сообщений, что и настоящая модель, и выбирает следующий шаг по
результатам инструментов. Реальное качество решений qwen2.5-coder:32b
этим не проверяется — только протокол и обвязка.
"""

import base64
import hmac
import json
import time

from .fake_server import FakeJsonServer, ScriptedPlanner  # noqa: F401 — ScriptedPlanner реэкспорт

MODELS = ('qwen2.5-coder:32b', 'llama3.1:8b')


class FakeOllama(FakeJsonServer):
    """Подставной Ollama на петле. requests — журнал запросов без заголовка Authorization."""

    authenticate_header = 'Basic realm="ollama"'

    def __init__(self, username='pilot', password='pilot-secret', mode='tools',
                 certificate=None, private_key=None, host='127.0.0.1', port=0):
        self.username = username
        self.password = password
        self.mode = mode
        self.planner = ScriptedPlanner(repeat_first_assign=(mode == 'repeat-assign'))
        super().__init__(certificate=certificate, private_key=private_key, host=host, port=port)

    def authorized(self, header):
        expected = 'Basic ' + base64.b64encode(('%s:%s' % (self.username, self.password))
                                               .encode('utf-8')).decode('ascii')
        return hmac.compare_digest((header or '').encode(), expected.encode())

    def handle(self, method, path, body):
        if method == 'GET' and path.endswith('/api/tags'):
            return 200, {'models': [
                {'name': name, 'model': name, 'modified_at': '2026-11-01T00:00:00Z',
                 'size': 0, 'digest': '0' * 64, 'details': {'format': 'gguf'}}
                for name in MODELS]}
        if method == 'POST' and path.endswith('/api/chat'):
            return self.chat(body)
        return 404, {'error': 'not found'}

    def chat(self, body):
        """Ответ /api/chat: (код, объект)."""
        model = body.get('model')
        if model not in MODELS:
            return 404, {'error': 'model "%s" not found, try pulling it first' % model}
        tools = body.get('tools')
        if tools and self.mode == 'no-tools':
            return 400, {'error': 'registry.ollama.ai/library/%s does not support tools' % model}
        if body.get('stream', True) is not False:
            return 400, {'error': 'подставной endpoint отвечает только на stream:false'}
        message = {'role': 'assistant', 'content': ''}
        tool_names = {tool['function']['name'] for tool in tools or []}
        if tool_names == {'get_pilot_marker'} and self.mode != 'text-tool-calls':
            return 200, self.marker_reply(model, body.get('messages', []), message)
        step = self.planner.next_step(body.get('messages', []))
        if body.get('format') is not None and not tools:
            # Режим по схеме: ход модели — JSON-объект в content.
            if step[0] == 'call':
                message['content'] = json.dumps(dict(step[2], action=step[1]), ensure_ascii=False)
            else:
                message['content'] = json.dumps({'action': 'final', 'answer': step[1]}, ensure_ascii=False)
        elif step[0] == 'call' and tools and self.mode == 'text-tool-calls':
            message['content'] = json.dumps({'name': step[1], 'arguments': step[2]}, ensure_ascii=False)
        elif step[0] == 'call' and tools:
            message['tool_calls'] = [{'function': {'name': step[1], 'arguments': step[2]}}]
        else:
            message['content'] = step[1] if step[0] == 'final' else json.dumps(step[2])
        return 200, {'model': model, 'created_at': time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime()),
                     'message': message, 'done': True, 'done_reason': 'stop'}

    @staticmethod
    def marker_reply(model, messages, message):
        """Проверка probe: вызвать get_pilot_marker, затем пересказать его итог."""
        results = [item for item in messages if item.get('role') == 'tool']
        if results:
            message['content'] = 'Маркер: %s' % json.loads(results[-1]['content'])['marker']
        else:
            message['tool_calls'] = [{'function': {'name': 'get_pilot_marker', 'arguments': {}}}]
        return {'model': model, 'message': message, 'done': True, 'done_reason': 'stop'}
