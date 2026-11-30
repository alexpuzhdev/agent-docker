"""Общий HTTPS-транспорт к модели и правила обращения с секретами.

Используется обоими провайдерами — Ollama (/api/chat) и LiteLLM
(/v1/chat/completions):

  * только https; http — лишь для петлевого подставного endpoint с явным
    флагом allow_loopback_http;
  * TLS проверяется штатно: системное хранилище плюс, при необходимости,
    доверенная цепочка из ca_file. Отключения проверки (аналога
    verifySsl:false) нет вовсе;
  * перенаправления не выполняются: заголовок Authorization не уходит на
    другой хост;
  * петлевой endpoint не уходит в корпоративный прокси, остальные следуют
    HTTPS_PROXY/NO_PROXY окружения;
  * секреты (пароль, ключ, заголовок Authorization) вычищаются из текста
    ошибок сервера: LiteLLM, например, может повторить часть ключа в
    сообщении об отказе авторизации;
  * RequestGuard не даёт отправить модели запрос, где встречаются заданные
    фрагменты — адрес и токен MCP Atrice.
"""

import http.client
import ipaddress
import json
import os
import ssl
import stat
import urllib.error
import urllib.parse
import urllib.request

LOOPBACK_NAMES = {'localhost'}
RESPONSE_LIMIT = 4 * 1024 * 1024
ERROR_BODY_LIMIT = 65536
MINIMUM_SECRET_LENGTH = 4


class ProviderError(Exception):
    """Отказ endpoint модели. status — код HTTP или метка транспорта."""

    def __init__(self, status, message):
        super().__init__('%s: %s' % (status, message))
        self.status = status
        self.message = message


class ToolsUnsupported(ProviderError):
    """Модель или прокси не принимает tools: нужен режим по схеме."""


class StructuredOutputUnsupported(ProviderError):
    """Модель или прокси не принимает запрошенный вид структурированного ответа."""


class ForbiddenRequestContent(ProviderError):
    """Запрос к модели содержал то, что модели знать нельзя (адрес или токен MCP)."""


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, request, response, code, message, headers, new_url):
        raise ProviderError(code, 'Endpoint ответил перенаправлением; клиент их не выполняет.')


class PrivateFile:
    """Файл с секретом: обычный файл, доступный только владельцу."""

    def __init__(self, path):
        self.path = os.fspath(path)

    def first_line(self):
        status = os.stat(self.path)
        if not stat.S_ISREG(status.st_mode):
            raise PermissionError('Файл секрета %s не является обычным файлом.' % self.path)
        if status.st_mode & (stat.S_IRWXG | stat.S_IRWXO):
            raise PermissionError('Файл секрета %s доступен не только владельцу (нужно chmod 600).' % self.path)
        with open(self.path, encoding='utf-8') as source:
            return source.readline().rstrip('\r\n')


class SecretRedactor:
    """Заменяет секреты в произвольном тексте на <скрыто>."""

    def __init__(self, secrets=()):
        self.secrets = sorted({secret for secret in secrets if secret and len(secret) >= MINIMUM_SECRET_LENGTH},
                              key=len, reverse=True)

    def clean(self, text):
        for secret in self.secrets:
            text = text.replace(secret, '<скрыто>')
        return text


class RequestGuard:
    """Отказ отправить модели тело запроса, содержащее запрещённые фрагменты."""

    def __init__(self, fragments=()):
        self.fragments = [fragment for fragment in fragments if fragment and len(fragment) >= MINIMUM_SECRET_LENGTH]

    def forbid(self, fragments):
        self.fragments += [fragment for fragment in fragments
                           if fragment and len(fragment) >= MINIMUM_SECRET_LENGTH]

    def check(self, encoded_body):
        text = encoded_body.decode('utf-8')
        if any(fragment in text for fragment in self.fragments):
            raise ForbiddenRequestContent('guard', 'Запрос к модели содержит адрес или токен MCP; не отправлен.')


class JsonHttpsTransport:
    """JSON поверх HTTPS к одному базовому адресу с проверенным TLS."""

    def __init__(self, base_url, ca_file=None, timeout=300, allow_loopback_http=False, label='endpoint'):
        parsed = urllib.parse.urlsplit(base_url)
        if parsed.scheme not in ('https', 'http') or not parsed.hostname:
            raise ValueError('Адрес %s должен быть https://host[:port][/путь].' % label)
        if parsed.username or parsed.password:
            raise ValueError('Учётные данные в адресе не принимаются: передайте их файлом.')
        if parsed.query or parsed.fragment:
            raise ValueError('В адресе %s не должно быть query и fragment.' % label)
        loopback = self.is_loopback(parsed.hostname)
        if parsed.scheme == 'http' and not (allow_loopback_http and loopback):
            raise ValueError('Открытый http допустим только для петлевого подставного endpoint.')
        self.base_url = base_url.rstrip('/')
        self.host = parsed.hostname
        self.timeout = timeout
        self.guard = RequestGuard()
        handlers = [NoRedirect()]
        if loopback:
            handlers.append(urllib.request.ProxyHandler({}))
        if parsed.scheme == 'https':
            context = ssl.create_default_context()
            if ca_file:
                context.load_verify_locations(cafile=ca_file)
            context.minimum_version = ssl.TLSVersion.TLSv1_2
            # check_hostname и CERT_REQUIRED остаются значениями по умолчанию.
            handlers.append(urllib.request.HTTPSHandler(context=context))
        self.opener = urllib.request.build_opener(*handlers)

    @staticmethod
    def is_loopback(hostname):
        if hostname in LOOPBACK_NAMES:
            return True
        try:
            return ipaddress.ip_address(hostname).is_loopback
        except ValueError:
            return False

    def exchange(self, method, path, body, headers, redactor, failure):
        """Ответ-объект JSON или исключение от failure(status, сообщение)."""
        merged = {'Accept': 'application/json'}
        merged.update(headers)
        data = None
        if body is not None:
            data = json.dumps(body, ensure_ascii=False).encode('utf-8')
            self.guard.check(data)
            merged['Content-Type'] = 'application/json'
        request = urllib.request.Request(self.base_url + path, data=data, headers=merged, method=method)
        try:
            with self.opener.open(request, timeout=self.timeout) as response:
                payload = response.read(RESPONSE_LIMIT + 1)
        except urllib.error.HTTPError as error:
            raise failure(error.code, redactor.clean(self.error_text(error.read(ERROR_BODY_LIMIT)))) from None
        except urllib.error.URLError as error:
            raise ProviderError('transport', redactor.clean(str(error.reason))) from None
        except (TimeoutError, ConnectionError, http.client.HTTPException, OSError) as error:
            # Тайм-аут чтения и оборванное соединение urllib не заворачивает в URLError:
            # getresponse() вызывается вне его обработчика.
            raise ProviderError('transport', redactor.clean('%s: %s' % (type(error).__name__, error))) from None
        if len(payload) > RESPONSE_LIMIT:
            raise ProviderError('too-large', 'Ответ модели превысил предел.')
        try:
            reply = json.loads(payload)
        except (json.JSONDecodeError, UnicodeDecodeError):
            raise ProviderError('bad-json', 'Ответ модели не JSON (потоковый ответ не отключён?).') from None
        if not isinstance(reply, dict):
            raise ProviderError('bad-json', 'Ответ модели не является объектом JSON.')
        return reply

    @staticmethod
    def error_text(payload):
        """Текст ошибки из {"error": "..."} (Ollama) или {"error": {"message": ...}} (OpenAI/LiteLLM)."""
        try:
            error = json.loads(payload).get('error', '')
        except (json.JSONDecodeError, UnicodeDecodeError, AttributeError):
            return payload[:300].decode('utf-8', 'replace')
        if isinstance(error, dict):
            return str(error.get('message', ''))[:2000]
        return str(error)[:2000]
