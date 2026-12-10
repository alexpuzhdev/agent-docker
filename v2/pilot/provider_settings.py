"""Настройки провайдера модели: файл JSON без секретов плюс аргументы командной строки.

Пример (provider.example.json):

  {"provider": "litellm",
   "base_url": "https://litellm.corp.example/v1",
   "model": "corp-coder-large",
   "api_key_file": "~/.config/atrice-pilot/litellm.key",
   "ca_file": "/etc/ssl/corp/ca.pem",
   "structured_output": "json_schema",
   "timeout": 300}

Секрет в файле настроек не допускается: ключ или пароль задаётся только
путём к файлу с правами 0600 (api_key_file / credentials_file) или именем
переменной окружения (api_key_env; для Ollama — OLLAMA_PILOT_USER и
OLLAMA_PILOT_PASSWORD). Поля, похожие на секрет (api_key, password, token…),
отклоняются. Отключения проверки TLS среди настроек нет.
"""

import json
import os
import re
from dataclasses import dataclass, fields

from .chat_providers import STRUCTURED_MODES, LiteLLMChatProvider, OllamaChatProvider
from .litellm_client import DEFAULT_KEY_VARIABLE, ApiKey, LiteLLMEndpoint
from .ollama_client import BasicCredentials, OllamaEndpoint

PROVIDERS = ('litellm', 'ollama')
DEFAULT_MODELS = {'ollama': 'qwen2.5-coder:32b'}
SECRET_LOOKING = ('api_key', 'apikey', 'key', 'password', 'secret', 'token', 'authorization')
ENVIRONMENT_NAME = re.compile(r'^[A-Z_][A-Z0-9_]{0,63}$')


class SettingsError(ValueError):
    pass


@dataclass
class ProviderSettings:
    provider: str = 'litellm'
    base_url: str = ''
    model: str = ''
    api_key_file: str = ''
    api_key_env: str = DEFAULT_KEY_VARIABLE
    credentials_file: str = ''
    ca_file: str = ''
    structured_output: str = 'json_schema'
    context_tokens: int = 8192
    timeout: int = 300
    verify_tls: bool = True

    @classmethod
    def names(cls):
        return {item.name for item in fields(cls)}

    @classmethod
    def from_file(cls, path):
        with open(os.path.expanduser(path), encoding='utf-8') as source:
            values = json.load(source)
        if not isinstance(values, dict):
            raise SettingsError('Файл настроек должен содержать объект JSON.')
        for name in values:
            if name in SECRET_LOOKING:
                raise SettingsError('Поле %r похоже на секрет: секреты задаются только файлом 0600 '
                                    'или переменной окружения.' % name)
        unknown = set(values) - cls.names()
        if unknown:
            raise SettingsError('Неизвестные поля настроек: %s' % ', '.join(sorted(unknown)))
        return cls().merged(values)

    def merged(self, overrides):
        """Копия с непустыми значениями из overrides (аргументы командной строки)."""
        values = {item.name: getattr(self, item.name) for item in fields(self)}
        values.update({name: value for name, value in overrides.items()
                       if name in values and value not in (None, '')})
        settings = ProviderSettings(**values)
        settings.validate()
        return settings

    def validate(self):
        if self.provider not in PROVIDERS:
            raise SettingsError('provider: %s' % ' | '.join(PROVIDERS))
        if self.structured_output not in STRUCTURED_MODES:
            raise SettingsError('structured_output: %s' % ' | '.join(STRUCTURED_MODES))
        if not isinstance(self.api_key_env, str) or not ENVIRONMENT_NAME.match(self.api_key_env):
            # Значение не повторяется в сообщении: сюда по ошибке могли вписать сам ключ.
            raise SettingsError('api_key_env должен быть именем переменной окружения (A-Z, 0-9, _), '
                                'а не самим ключом.')
        if self.verify_tls is not True:
            raise SettingsError('Проверку TLS отключить нельзя: укажите ca_file с доверенной цепочкой.')
        for name in ('context_tokens', 'timeout'):
            value = getattr(self, name)
            if not isinstance(value, int) or isinstance(value, bool) or value <= 0:
                raise SettingsError('%s должен быть положительным целым.' % name)

    @property
    def model_name(self):
        return self.model or DEFAULT_MODELS.get(self.provider, '')

    def path(self, value):
        return os.path.expanduser(value) if value else None

    def api_key(self):
        if self.api_key_file:
            return ApiKey.from_file(self.path(self.api_key_file))
        return ApiKey.from_environment(self.api_key_env)

    def ollama_credentials(self):
        if self.credentials_file:
            return BasicCredentials.from_file(self.path(self.credentials_file))
        return BasicCredentials.from_environment()

    def build_provider(self, allow_loopback_http=False):
        """Провайдер для цикла и проверки. Секрет читается здесь и дальше не выходит."""
        try:
            return self.constructed_provider(allow_loopback_http)
        except ValueError as problem:  # адрес не https, негодный ключ и т. п.
            raise SettingsError(str(problem)) from None

    def constructed_provider(self, allow_loopback_http):
        if not self.base_url:
            raise SettingsError('Не задан base_url.')
        if not self.model_name:
            raise SettingsError('Не задано имя модели (model): для LiteLLM это имя модели в LiteLLM.')
        if self.provider == 'litellm':
            key = self.api_key()
            if key is None:
                raise SettingsError('Нет ключа LiteLLM: api_key_file (0600) или переменная %s.' % self.api_key_env)
            endpoint = LiteLLMEndpoint(self.base_url, key, ca_file=self.path(self.ca_file), timeout=self.timeout,
                                       allow_loopback_http=allow_loopback_http)
            return LiteLLMChatProvider(endpoint, self.model_name, structured=self.structured_output)
        credentials = self.ollama_credentials()
        if credentials is None:
            raise SettingsError('Нет учётных данных Ollama: credentials_file (0600) или '
                                'OLLAMA_PILOT_USER/OLLAMA_PILOT_PASSWORD.')
        endpoint = OllamaEndpoint(self.base_url, credentials, ca_file=self.path(self.ca_file), timeout=self.timeout,
                                  allow_loopback_http=allow_loopback_http, context_tokens=self.context_tokens)
        return OllamaChatProvider(endpoint, self.model_name)
