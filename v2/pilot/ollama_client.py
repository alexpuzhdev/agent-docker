"""Клиент Ollama (запасной провайдер): /api/tags и /api/chat поверх HTTPS + Basic.

Правила транспорта (https, TLS, без перенаправлений, прокси) — в
transport.JsonHttpsTransport. Здесь — только протокол Ollama:

  * учётные данные — файл user:password с правами 0600 или переменные
    OLLAMA_PILOT_USER / OLLAMA_PILOT_PASSWORD; в repr, исключения и журналы
    не попадают;
  * путь apiBase сохраняется: https://host/ollama + /api/chat даёт
    https://host/ollama/api/chat, как у Continue за обратным прокси;
  * stream:false и явный num_ctx в каждом запросе /api/chat.
"""

import base64
import os

from .transport import (JsonHttpsTransport, NoRedirect, PrivateFile, ProviderError,  # noqa: F401 — NoRedirect реэкспорт
                        SecretRedactor, ToolsUnsupported)

# Прежнее имя исключения сохранено для вызывающих: это общий отказ провайдера.
OllamaError = ProviderError


class BasicCredentials:
    """Пара логин:пароль для HTTP Basic. Значение никогда не печатается."""

    def __init__(self, username, password):
        if not username or ':' in username or not password:
            raise ValueError('Нужны непустые логин без двоеточия и пароль.')
        self.username = username
        self._password = password

    def __repr__(self):
        return 'BasicCredentials(username=%r, password=<скрыт>)' % self.username

    @classmethod
    def from_file(cls, path):
        """Файл из одной строки user:password, доступный только владельцу."""
        username, separator, password = PrivateFile(path).first_line().partition(':')
        if not separator:
            raise ValueError('Файл учётных данных должен содержать строку user:password.')
        return cls(username, password)

    @classmethod
    def from_environment(cls, environment=os.environ):
        username = environment.get('OLLAMA_PILOT_USER')
        password = environment.get('OLLAMA_PILOT_PASSWORD')
        if not username or not password:
            return None
        return cls(username, password)

    def header(self):
        token = base64.b64encode(('%s:%s' % (self.username, self._password)).encode('utf-8'))
        return 'Basic ' + token.decode('ascii')

    def sensitive_fragments(self):
        # Логин не секрет и часто совпадает с обычными словами (pilot, dev):
        # поиск по нему давал бы ложные срабатывания. Секрет — пароль.
        return [self._password, self.header(), self.header().split(' ', 1)[1]]


class OllamaEndpoint:
    """Один endpoint Ollama с проверенным TLS и Basic Auth."""

    def __init__(self, base_url, credentials=None, ca_file=None, timeout=300,
                 allow_loopback_http=False, context_tokens=8192):
        self.transport = JsonHttpsTransport(base_url, ca_file=ca_file, timeout=timeout,
                                            allow_loopback_http=allow_loopback_http, label='Ollama')
        self.base_url = self.transport.base_url
        self.host = self.transport.host
        self.credentials = credentials
        self.redactor = SecretRedactor(credentials.sensitive_fragments() if credentials else ())
        # num_ctx задаётся явно: при значении сервера по умолчанию (2–4 тыс.)
        # история со схемами инструментов обрезалась бы без предупреждения.
        self.default_options = {'temperature': 0, 'num_ctx': context_tokens}

    @staticmethod
    def is_loopback(hostname):
        return JsonHttpsTransport.is_loopback(hostname)

    def sensitive_fragments(self):
        """Что не должно попасть рабочим: адрес и учётные данные."""
        fragments = [self.base_url, self.host]
        if self.credentials:
            fragments += self.credentials.sensitive_fragments()
        return fragments

    def forbid_in_requests(self, fragments):
        """Фрагменты, которые не должны уйти модели (адрес и токен MCP)."""
        self.transport.guard.forbid(fragments)

    def request(self, method, path, body=None):
        headers = {'Authorization': self.credentials.header()} if self.credentials else {}
        return self.transport.exchange(method, path, body, headers, self.redactor, self.failure)

    @staticmethod
    def failure(status, message):
        if status == 401:
            return ProviderError(401, 'Неверные или отсутствующие учётные данные Basic.')
        if status == 400 and 'does not support tools' in message:
            return ToolsUnsupported(status, message)
        return ProviderError(status, message)

    def tags(self):
        reply = self.request('GET', '/api/tags')
        return [model.get('name') or model.get('model') for model in reply.get('models', [])
                if isinstance(model, dict)]

    def chat(self, model, messages, tools=None, response_format=None, options=None):
        body = {'model': model, 'messages': messages, 'stream': False,
                'options': options or dict(self.default_options)}
        if tools:
            body['tools'] = tools
        if response_format is not None:
            body['format'] = response_format
        return self.request('POST', '/api/chat', body)
