"""Клиент LiteLLM (основной провайдер): OpenAI-совместимые /v1/models и /v1/chat/completions.

LiteLLM здесь только модель: он получает описания функций (tools типа
"function") и историю диалога и возвращает предложенные tool_calls.
Исполняет инструменты не он, а цикл оркестратора через сервис Atrice.
Ни адреса, ни токена MCP Atrice в запросах нет: tools передаются как
JSON Schema функций, без mcp_servers и без инструментов типа "mcp",
а RequestGuard транспорта отказывается отправлять тело с адресом или
токеном MCP.

Ключ — виртуальный ключ LiteLLM (Authorization: Bearer). Источник — файл
из одной строки с правами 0600 или переменная окружения (по умолчанию
LITELLM_PILOT_API_KEY). Ключ не печатается и вычищается из текста ошибок
сервера.

Базовый адрес задаётся как у OpenAI SDK: https://host[/префикс]/v1. Если
/v1 в конце нет, он добавляется.
"""

import os
import re

from .transport import (JsonHttpsTransport, PrivateFile, ProviderError, SecretRedactor,
                        StructuredOutputUnsupported, ToolsUnsupported)

DEFAULT_KEY_VARIABLE = 'LITELLM_PILOT_API_KEY'
UNSUPPORTED_MARKERS = ('does not support', "doesn't support", 'do not support', "don't support",
                       'not supported', 'unsupportedparams', 'unsupported param', 'not support',
                       'is not available')
# vLLM за LiteLLM без парсера вызовов отвечает именно так.
TOOL_PARSER_MARKERS = ('tool-call-parser', 'enable-auto-tool-choice', 'tool choice requires')
# Отказ именно в инструментах как параметре или возможности, а не любое
# упоминание слова tool: «role 'tool' is not supported here» — ошибка нашей
# истории, её нельзя прятать за переходом в режим схемы.
TOOLS_FEATURE = re.compile(r"\btools\b|tool_choice|\btool use\b|\btool calling\b|\bfunction calling\b|"
                           r"\btool calls\b|\bsupport tool\b")
STRUCTURED_FEATURE = re.compile(r'response_format|json_schema|json_object|structured output')


class ApiKey:
    """Виртуальный ключ LiteLLM. Значение никогда не печатается."""

    def __init__(self, value):
        if not value or any(character.isspace() for character in value):
            raise ValueError('Ключ должен быть непустой строкой без пробелов.')
        self._value = value

    def __repr__(self):
        return 'ApiKey(<скрыт>)'

    @classmethod
    def from_file(cls, path):
        return cls(PrivateFile(path).first_line().strip())

    @classmethod
    def from_environment(cls, variable=DEFAULT_KEY_VARIABLE, environment=os.environ):
        value = environment.get(variable)
        return cls(value) if value else None

    def header(self):
        return 'Bearer ' + self._value

    def sensitive_fragments(self):
        return [self._value, self.header()]


class LiteLLMEndpoint:
    """OpenAI-совместимый endpoint LiteLLM с проверенным TLS и ключом."""

    def __init__(self, base_url, api_key, ca_file=None, timeout=300, allow_loopback_http=False):
        if api_key is None:
            raise ValueError('Для LiteLLM нужен ключ (файл 0600 или переменная окружения).')
        base_url = base_url.rstrip('/')
        if not base_url.endswith('/v1'):
            base_url += '/v1'
        self.transport = JsonHttpsTransport(base_url, ca_file=ca_file, timeout=timeout,
                                            allow_loopback_http=allow_loopback_http, label='LiteLLM')
        self.base_url = self.transport.base_url
        self.host = self.transport.host
        self.api_key = api_key
        self.redactor = SecretRedactor(api_key.sensitive_fragments())

    def sensitive_fragments(self):
        """Что не должно попасть рабочим: адрес и ключ."""
        return [self.base_url, self.host] + self.api_key.sensitive_fragments()

    def forbid_in_requests(self, fragments):
        self.transport.guard.forbid(fragments)

    def request(self, method, path, body=None):
        sent_tools = bool(body and body.get('tools'))
        sent_format = bool(body and body.get('response_format') is not None)

        def failure(status, message):
            return self.failure(status, message, sent_tools=sent_tools, sent_format=sent_format)

        return self.transport.exchange(method, path, body, {'Authorization': self.api_key.header()},
                                       self.redactor, failure)

    @staticmethod
    def failure(status, message, sent_tools=False, sent_format=False):
        """Отказ сервера с учётом того, что было в запросе.

        Классификация опирается и на текст, и на тело запроса: отказ «does not
        support tools» в ответ на запрос только с response_format значит, что
        LiteLLM реализует json_schema через вызов инструмента и структурированный
        ответ этого вида недоступен, а не что надо отключать tools.
        """
        lowered = message.lower()
        if status == 401:
            return ProviderError(401, 'Ключ LiteLLM отклонён (401).')
        if status == 403:
            return ProviderError(403, 'Ключу LiteLLM это действие или модель не разрешены (403): %s' % message)
        if status in (400, 422):
            unsupported = any(marker in lowered for marker in UNSUPPORTED_MARKERS)
            parser_missing = any(marker in lowered for marker in TOOL_PARSER_MARKERS)
            if sent_tools and ((unsupported and TOOLS_FEATURE.search(lowered)) or parser_missing):
                return ToolsUnsupported(status, message)
            if sent_format and not sent_tools and (unsupported or parser_missing):
                return StructuredOutputUnsupported(status, message)
            if sent_format and unsupported and STRUCTURED_FEATURE.search(lowered):
                return StructuredOutputUnsupported(status, message)
        return ProviderError(status, message)

    def models(self):
        """Модели, видимые ключу. 401/403/404 — исключение ProviderError."""
        reply = self.request('GET', '/models')
        return [model.get('id') for model in reply.get('data', []) if isinstance(model, dict)]

    def chat_completions(self, model, messages, tools=None, response_format=None, temperature=0):
        body = {'model': model, 'messages': messages, 'stream': False, 'temperature': temperature}
        if tools:
            body['tools'] = tools
            body['tool_choice'] = 'auto'
            # parallel_tool_calls не передаётся: часть бэкендов за LiteLLM его не
            # принимает, и отказ выглядел бы как «tools не поддерживаются».
            # Несколько вызовов за ход цикл выполняет по очереди.
        if response_format is not None:
            body['response_format'] = response_format
        return self.request('POST', '/chat/completions', body)
