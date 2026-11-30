"""Подставной LiteLLM-прокси (OpenAI-совместимый) для пилота.

Повторяет ту часть протокола, на которую опирается оркестратор:
  GET  /v1/models            — модели, видимые ключу (или 403 в режиме
                               models-forbidden);
  POST /v1/chat/completions  — tools (только type:"function"), tool_calls
                               с id и arguments строкой JSON, role:"tool"
                               с tool_call_id, response_format;
  Authorization: Bearer      — 401 при неверном ключе; текст отказа нарочно
                               повторяет полученный ключ, чтобы проверить,
                               что клиент вычищает его из ошибок;
  TLS                        — по желанию.

Сервер строже настоящего в том, что проверяет пилот: каждый tool_call
ассистента должен получить ответ role:"tool" с тем же tool_call_id, иначе
400, как у OpenAI; arguments в истории должны быть строкой; инструменты
другого типа (например "mcp") и stream:true отклоняются.

Режимы (mode):
  tools                  — структурированные tool_calls;
  repeat-assign          — как tools, первое назначение приходит дважды;
  text-tool-calls        — вызов текстом в ```json``` вместо tool_calls;
  no-tools               — tools: 400 UnsupportedParamsError; json_schema работает;
  no-tools-json-object   — tools и json_schema отклоняются, json_object работает;
  no-tools-no-structured — tools и любой response_format отклоняются;
                           ответ — JSON в ```json``` по инструкции в тексте;
  models-forbidden       — как tools, но /v1/models недоступен ключу (403);
  schema-via-tools       — tools отклоняются, и json_schema отклоняется тем же
                           текстом «does not support tools» (LiteLLM реализует
                           json_schema для части бэкендов через вызов
                           инструмента); json_object работает;
  parallel-calls         — несколько tool_calls за ход (два list_sessions,
                           маркер вызывается дважды);
  echo-key-403           — chat отвечает 403 и повторяет ключ в тексте ошибки;
  slow                   — chat отвечает через 2 с (проверка тайм-аута).
"""

import hmac
import json
import time

from .fake_server import FakeJsonServer, ScriptedPlanner

MODELS = ('corp-coder-large', 'corp-general')
TOOLS_UNSUPPORTED = ('no-tools', 'no-tools-json-object', 'no-tools-no-structured', 'schema-via-tools')


class FakeLiteLLM(FakeJsonServer):
    authenticate_header = 'Bearer'

    def __init__(self, api_key='sk-pilot-test-key', mode='tools', certificate=None, private_key=None,
                 host='127.0.0.1', port=0):
        self.api_key = api_key
        self.mode = mode
        self.planner = ScriptedPlanner(repeat_first_assign=(mode == 'repeat-assign'))
        self.call_counter = 0
        super().__init__(certificate=certificate, private_key=private_key, host=host, port=port)

    def authorized(self, header):
        return hmac.compare_digest((header or '').encode(), ('Bearer ' + self.api_key).encode())

    def unauthorized(self, header):
        received = (header or '').partition(' ')[2]
        return 401, {'error': {'message': 'Authentication Error, Invalid proxy server token passed. '
                                          'Received API Key = %s' % received,
                               'type': 'auth_error', 'param': 'None', 'code': '401'}}

    @staticmethod
    def error(status, message, kind='invalid_request_error'):
        return status, {'error': {'message': message, 'type': kind, 'param': None, 'code': str(status)}}

    def handle(self, method, path, body):
        if method == 'GET' and path.endswith('/v1/models'):
            if self.mode == 'models-forbidden':
                return self.error(403, 'This key is not allowed to list models.', 'auth_error')
            return 200, {'object': 'list', 'data': [{'id': name, 'object': 'model', 'created': 1767225600,
                                                     'owned_by': 'openai'} for name in MODELS]}
        if method == 'POST' and path.endswith('/v1/chat/completions'):
            return self.completions(body)
        return self.error(404, 'Not Found')

    def history_problem(self, messages):
        """Нарушение порядка tool_calls -> role:tool (как проверяет OpenAI) или None."""
        pending = set()
        for message in messages:
            role = message.get('role')
            if role == 'assistant' and message.get('tool_calls'):
                if pending:
                    return 'tool_call_ids did not have response messages: %s' % sorted(pending)
                for call in message['tool_calls']:
                    if call.get('type') != 'function' or not isinstance(call.get('function', {}).get('arguments'), str):
                        return 'assistant tool_calls must have type function and string arguments'
                    pending.add(call.get('id'))
            elif role == 'tool':
                if message.get('tool_call_id') not in pending:
                    return "Invalid parameter: messages with role 'tool' must be a response to a preceeding " \
                           "message with 'tool_calls' (tool_call_id=%s)" % message.get('tool_call_id')
                pending.discard(message['tool_call_id'])
            elif pending:
                return 'tool_call_ids did not have response messages: %s' % sorted(pending)
        if pending:
            return 'tool_call_ids did not have response messages: %s' % sorted(pending)
        return None

    def completions(self, body):
        if self.mode == 'slow':
            time.sleep(2)
        if self.mode == 'echo-key-403':
            return self.error(403, 'Key %s is over budget for this model.' % self.api_key, 'budget_exceeded')
        model = body.get('model')
        if model not in MODELS:
            return self.error(400, 'Invalid model name passed in model=%s. Call `/v1/models` to view '
                                   'available models for your key.' % model)
        if body.get('stream'):
            return self.error(400, 'подставной LiteLLM отвечает только на stream:false')
        tools = body.get('tools') or []
        if any(tool.get('type') != 'function' for tool in tools):
            return self.error(400, 'подставной LiteLLM принимает только tools типа function')
        if tools and self.mode in TOOLS_UNSUPPORTED:
            return self.error(400, 'litellm.UnsupportedParamsError: openai does not support parameters: '
                                   "['tools', 'tool_choice'], for model=%s." % model)
        response_format = body.get('response_format')
        if response_format is not None:
            kind = response_format.get('type')
            if kind == 'json_schema' and self.mode == 'schema-via-tools':
                return self.error(400, 'litellm.BadRequestError: model %s does not support tools '
                                       '(json_schema is implemented as a forced tool call)' % model)
            if (kind == 'json_schema' and self.mode in ('no-tools-json-object', 'no-tools-no-structured')) or \
                    (kind == 'json_object' and self.mode == 'no-tools-no-structured'):
                return self.error(400, 'litellm.UnsupportedParamsError: model does not support parameters: '
                                       "['response_format'] with type=%s" % kind)
        messages = body.get('messages') or []
        problem = self.history_problem(messages)
        if problem:
            return self.error(400, problem)
        tool_names = {tool['function']['name'] for tool in tools}
        if tool_names == {'get_pilot_marker'} and self.mode != 'text-tool-calls':
            return 200, self.completion(model, self.marker_message(messages))
        system = next((message.get('content') or '' for message in messages if message.get('role') == 'system'), '')
        schema_turn = not tools and (response_format is not None or '"action"' in system)
        if not tools and not schema_turn and not any('ЗАДАЧА:' in (message.get('content') or '')
                                                    for message in messages):
            return 200, self.completion(model, {'role': 'assistant', 'content': 'Готов.'})
        step = self.planner.next_step(messages)
        message = {'role': 'assistant', 'content': None}
        if schema_turn:
            value = dict(step[2], action=step[1]) if step[0] == 'call' else {'action': 'final', 'answer': step[1]}
            text = json.dumps(value, ensure_ascii=False)
            # Без response_format модель часто заворачивает JSON в ```json```.
            message['content'] = text if response_format is not None else 'Ответ:\n```json\n%s\n```' % text
        elif step[0] == 'call' and self.mode == 'text-tool-calls':
            message['content'] = 'Вызываю инструмент:\n```json\n%s\n```' % json.dumps(
                {'name': step[1], 'arguments': step[2]}, ensure_ascii=False)
        elif step[0] == 'call' and self.mode == 'parallel-calls' and step[1] == 'list_sessions':
            message['tool_calls'] = [self.tool_call(step[1], step[2]), self.tool_call(step[1], step[2])]
        elif step[0] == 'call':
            message['tool_calls'] = [self.tool_call(step[1], step[2])]
        else:
            message['content'] = step[1]
        return 200, self.completion(model, message)

    def tool_call(self, name, arguments):
        with self.lock:
            self.call_counter += 1
            number = self.call_counter
        return {'id': 'call_pilot_%04d' % number, 'type': 'function',
                'function': {'name': name, 'arguments': json.dumps(arguments, ensure_ascii=False)}}

    def marker_message(self, messages):
        """Проверка probe: вызвать get_pilot_marker, затем пересказать его итог."""
        results = [item for item in messages if item.get('role') == 'tool']
        if results:
            return {'role': 'assistant', 'content': 'Маркер: %s' % json.loads(results[-1]['content'])['marker']}
        calls = [self.tool_call('get_pilot_marker', {})]
        if self.mode == 'parallel-calls':
            calls.append(self.tool_call('get_pilot_marker', {}))
        return {'role': 'assistant', 'content': None, 'tool_calls': calls}

    @staticmethod
    def completion(model, message):
        return {'id': 'chatcmpl-pilot', 'object': 'chat.completion', 'created': int(time.time()), 'model': model,
                'choices': [{'index': 0, 'message': message,
                             'finish_reason': 'tool_calls' if message.get('tool_calls') else 'stop'}],
                'usage': {'prompt_tokens': 0, 'completion_tokens': 0, 'total_tokens': 0}}
