"""Провайдеры модели для цикла оркестратора: LiteLLM (основной) и Ollama (запасной).

Цикл ведёт историю диалога в нейтральном виде и не знает формата
провайдера:

  {'role': 'system' | 'user', 'content': str}
  {'role': 'assistant', 'content': str, 'tool_calls': [ToolCall, ...]}
  {'role': 'tool', 'call': ToolCall, 'content': str}

Провайдер переводит её в свой формат на каждом запросе:

  Ollama  — tool_calls[].function.arguments объектом, итог инструмента
            role:"tool" + tool_name; структурированный ответ — format;
  LiteLLM — tool_calls[] с id и arguments строкой JSON, итог инструмента
            role:"tool" + тот же tool_call_id; структурированный ответ —
            response_format json_schema, ниже json_object, ниже только
            инструкция в тексте (ответ всё равно проверяет ActionParser).

Интерфейс провайдера (ChatProvider): name, model, deviations,
sensitive_fragments(), forbid_in_requests(), complete().
"""

import json
import uuid
from dataclasses import dataclass, field
from typing import Protocol

from .transport import StructuredOutputUnsupported

STRUCTURED_MODES = ('json_schema', 'json_object', 'prompt')
# Имя для вызова, пришедшего без имени: история остаётся допустимой для строгого
# сервера, а ошибку модель видит в ответе инструмента (bad-arguments).
NAMELESS_CALL = 'invalid_tool_call'


@dataclass
class ToolCall:
    id: str
    name: str | None
    arguments: dict | None  # None — аргументы пришли негодными

    @classmethod
    def parsed(cls, identifier, name, arguments):
        if isinstance(arguments, str):
            try:
                arguments = json.loads(arguments) if arguments.strip() else {}
            except json.JSONDecodeError:
                arguments = None
        return cls(id=identifier or 'call_' + uuid.uuid4().hex[:24],
                   name=name if isinstance(name, str) else None,
                   arguments=arguments if isinstance(arguments, dict) else None)


@dataclass
class AssistantTurn:
    content: str
    tool_calls: list = field(default_factory=list)


class ChatProvider(Protocol):
    name: str
    model: str
    deviations: list

    def sensitive_fragments(self) -> list[str]: ...

    def forbid_in_requests(self, fragments) -> None: ...

    def complete(self, conversation, tools=None, json_schema=None) -> AssistantTurn: ...


class OllamaChatProvider:
    name = 'ollama'

    def __init__(self, endpoint, model):
        self.endpoint = endpoint
        self.model = model
        self.deviations = []

    def sensitive_fragments(self):
        return self.endpoint.sensitive_fragments()

    def forbid_in_requests(self, fragments):
        self.endpoint.forbid_in_requests(fragments)

    @staticmethod
    def render(conversation):
        wire = []
        for message in conversation:
            if message['role'] == 'assistant' and message.get('tool_calls'):
                wire.append({'role': 'assistant', 'content': message.get('content') or '',
                             'tool_calls': [{'function': {'name': call.name or NAMELESS_CALL,
                                                          'arguments': call.arguments or {}}}
                                            for call in message['tool_calls']]})
            elif message['role'] == 'tool':
                wire.append({'role': 'tool', 'tool_name': message['call'].name or NAMELESS_CALL,
                             'content': message['content']})
            else:
                wire.append({'role': message['role'], 'content': message.get('content') or ''})
        return wire

    def complete(self, conversation, tools=None, json_schema=None):
        reply = self.endpoint.chat(self.model, self.render(conversation), tools=tools, response_format=json_schema)
        message = reply.get('message') or {}
        calls = [ToolCall.parsed(call.get('id'), (call.get('function') or {}).get('name'),
                                 (call.get('function') or {}).get('arguments'))
                 for call in message.get('tool_calls') or [] if isinstance(call, dict)]
        return AssistantTurn(content=message.get('content') or '', tool_calls=calls)


class LiteLLMChatProvider:
    """OpenAI-совместимый провайдер. structured — с какого вида ответа начинать."""

    name = 'litellm'

    def __init__(self, endpoint, model, structured='json_schema'):
        if structured not in STRUCTURED_MODES:
            raise ValueError('structured: %s' % ' | '.join(STRUCTURED_MODES))
        self.endpoint = endpoint
        self.model = model
        self.structured = structured
        self.deviations = []

    def sensitive_fragments(self):
        return self.endpoint.sensitive_fragments()

    def forbid_in_requests(self, fragments):
        self.endpoint.forbid_in_requests(fragments)

    @staticmethod
    def render(conversation):
        wire = []
        for message in conversation:
            if message['role'] == 'assistant' and message.get('tool_calls'):
                wire.append({'role': 'assistant', 'content': message.get('content') or None,
                             'tool_calls': [{'id': call.id, 'type': 'function', 'function': {
                                 'name': call.name or NAMELESS_CALL,
                                 'arguments': json.dumps(call.arguments or {}, ensure_ascii=False)}}
                                 for call in message['tool_calls']]})
            elif message['role'] == 'tool':
                wire.append({'role': 'tool', 'tool_call_id': message['call'].id, 'content': message['content']})
            else:
                wire.append({'role': message['role'], 'content': message.get('content') or ''})
        return wire

    @staticmethod
    def response_format(mode, json_schema):
        if mode == 'json_schema':
            # strict:false — схема с необязательными полями; строгий режим OpenAI
            # требует все поля в required. Ответ всё равно проверяет ActionParser.
            return {'type': 'json_schema', 'json_schema': {
                'name': 'orchestrator_action', 'schema': json_schema, 'strict': False}}
        if mode == 'json_object':
            return {'type': 'json_object'}
        return None

    def complete(self, conversation, tools=None, json_schema=None):
        wire = self.render(conversation)
        while True:
            response_format = self.response_format(self.structured, json_schema) if json_schema else None
            try:
                reply = self.endpoint.chat_completions(self.model, wire, tools=tools, response_format=response_format)
                break
            except StructuredOutputUnsupported as refusal:
                if not json_schema or self.structured == 'prompt':
                    raise
                lower = STRUCTURED_MODES[STRUCTURED_MODES.index(self.structured) + 1]
                self.deviations.append('structured-%s-unsupported: %s' % (self.structured, refusal.message[:200]))
                self.structured = lower
        choices = reply.get('choices') or [{}]
        message = (choices[0] if isinstance(choices[0], dict) else {}).get('message') or {}
        calls = [ToolCall.parsed(call.get('id'), (call.get('function') or {}).get('name'),
                                 (call.get('function') or {}).get('arguments'))
                 for call in message.get('tool_calls') or [] if isinstance(call, dict)]
        return AssistantTurn(content=message.get('content') or '', tool_calls=calls)
