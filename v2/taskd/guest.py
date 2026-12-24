"""Исполнение в госте: кадры порта atrice.session и операции task-*.

Хост говорит с гостевой службой прямого входа (v2/session-responder.py) тем
же протоколом кадров: тип (1 байт), длина (4 байта, big-endian), содержимое.
Каждая операция — отдельное подключение:

  1. ping с меткой и ожидание pong с той же меткой. Порт один: если к нему
     подключён интерактивный прямой вход, pong не приходит, и запрос не
     отправляется вовсе — ChannelUnavailable, исход определён (ничего не
     сделано). В ответе ping должна быть возможность tasks.
  2. Запрос операции с меткой и, для доставки, кадр данных с поручением.
     Ответ сверяется по метке: кадр, оставшийся от прошлого обмена, за ответ
     не принимается. Нет ответа после отправки — ChannelLost: исход
     неизвестен, сверяет исполнитель по маркерам после срока not_after.

Каналы: RelayStream — настоящая ВМ через «manage.sh vm-task-relay» (байты в
контейнере перекладываются на /guest/session.sock); SocketStream — стенд и
тесты (сокет к той же гостевой службе в процессе).
"""

import hashlib
import json
import os
import secrets
import select
import signal
import struct
import subprocess
import time
from dataclasses import dataclass, field
from typing import Any

from .protocols import GuestChannel

API = 1
FRAME_DATA = 1
FRAME_CONTROL = 2
FRAME_LIMIT = 1 << 20
# Отчёт до 256 КБ и ещё байт: по нему исполнитель узнаёт «слишком большой».
REPORT_BYTES_MAX = 256 * 1024 + 1
DATA_CHUNK = 65536


class ChannelUnavailable(Exception):
    """Запрос не отправлен (нет pong или нет возможности tasks): ничего не сделано."""


class ChannelLost(Exception):
    """Запрос отправлен, ответа нет: исход неизвестен."""


class Frames:
    """Кадры канала atrice.session: тип, длина, полезная нагрузка."""

    @staticmethod
    def frame(kind, payload=b''):
        return struct.pack('>BI', kind, len(payload)) + payload

    @staticmethod
    def control(message):
        # ensure_ascii: на проводе только ASCII, непарный суррогат не роняет кодирование.
        return Frames.frame(FRAME_CONTROL, json.dumps(message, ensure_ascii=True).encode('ascii'))


class FrameReader:
    """Кадры из потока с методом read(timeout): байты, b'' — закрыт, None — нет данных к сроку."""

    def __init__(self, stream):
        self.stream = stream
        self.buffer = b''

    def next(self, deadline):
        """Следующий кадр до срока; None — срок вышел или поток закрыт."""
        while True:
            if len(self.buffer) >= 5:
                kind, length = struct.unpack('>BI', self.buffer[:5])
                if length > FRAME_LIMIT:
                    return None
                if len(self.buffer) >= 5 + length:
                    payload = self.buffer[5:5 + length]
                    self.buffer = self.buffer[5 + length:]
                    return kind, payload
            left = deadline - time.monotonic()
            if left <= 0:
                return None
            chunk = self.stream.read(left)
            if chunk is None:
                continue
            if not chunk:
                return None
            self.buffer += chunk


class SocketStream:
    def __init__(self, sock):
        self.sock = sock

    def write(self, data):
        self.sock.sendall(data)

    def read(self, timeout):
        if not select.select([self.sock], [], [], max(timeout, 0))[0]:
            return None
        return self.sock.recv(65536)

    def close(self):
        pass


class RelayStream:
    """Байтовый канал через manage.sh vm-task-relay (docker compose exec)."""

    def __init__(self, manage_sh, vm, environment=None):
        env = dict(environment or os.environ, VM=vm)
        # Своя группа процессов: при закрытии завершается и docker compose exec,
        # иначе он держал бы единственное подключение к порту.
        self.process = subprocess.Popen(['bash', str(manage_sh), 'vm-task-relay'], stdin=subprocess.PIPE,
                                        stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, env=env,
                                        start_new_session=True)

    def write(self, data):
        try:
            self.process.stdin.write(data)
            self.process.stdin.flush()
        except (BrokenPipeError, OSError):
            raise ChannelLost('канал закрылся при отправке') from None

    def read(self, timeout):
        descriptor = self.process.stdout.fileno()
        if not select.select([descriptor], [], [], max(timeout, 0))[0]:
            return None
        return os.read(descriptor, 65536)

    def close(self):
        try:
            self.process.stdin.close()
        except OSError:
            pass
        try:
            self.process.wait(2)
        except subprocess.TimeoutExpired:
            for signal_number in (signal.SIGTERM, signal.SIGKILL):
                try:
                    os.killpg(self.process.pid, signal_number)
                except ProcessLookupError:
                    break
                try:
                    self.process.wait(3)
                    break
                except subprocess.TimeoutExpired:
                    continue


class GuestProtocol(GuestChannel):
    def __init__(self, open_stream, ping_timeout=5.0, reply_timeout=30.0):
        self.open_stream = open_stream
        self.ping_timeout = ping_timeout
        self.reply_timeout = reply_timeout

    def request(self, message: dict[str, Any], payload: bytes | None = None) -> tuple[dict[str, Any], bytes]:
        """(ответ, данные). Бросает ChannelUnavailable или ChannelLost."""
        try:
            stream = self.open_stream()
        except OSError as problem:
            raise ChannelUnavailable('канал не открылся: %s' % problem.strerror) from None
        try:
            reader = FrameReader(stream)
            label = secrets.token_hex(8)
            try:
                stream.write(Frames.control({'api': API, 'op': 'ping', 'id': label + '-ping'}))
            except (ChannelLost, OSError):
                raise ChannelUnavailable('канал не принял ping') from None
            pong = self.reply(reader, label + '-ping', self.ping_timeout)
            if pong is None:
                raise ChannelUnavailable('гостевая служба не ответила на ping: порт занят или служба не запущена')
            required = {'tasks': 'в госте не установлены поручения (нет возможности tasks)'}
            if message.get('op') == 'chat':
                required['chat'] = 'Для чата обновите гостевую службу. Доступен вход через Ctrl+O.'
            for feature, reason in required.items():
                if feature not in (pong.get('features') or []):
                    raise ChannelUnavailable(reason)
            data = Frames.control(dict(message, api=API, id=label))
            if payload is not None:
                data += Frames.frame(FRAME_DATA, payload)
            try:
                stream.write(data)
            except OSError:
                raise ChannelLost('канал закрылся при отправке') from None
            reply = self.reply(reader, label, self.reply_timeout)
            if reply is None:
                raise ChannelLost('нет ответа гостевой службы')
            expected = reply.get('report_bytes') or 0
            if not isinstance(expected, int) or isinstance(expected, bool) or not 0 <= expected <= REPORT_BYTES_MAX:
                raise ChannelLost('ответ гостя с негодным report_bytes')
            collected = b''
            deadline = time.monotonic() + self.reply_timeout
            while len(collected) < expected:
                taken = reader.next(deadline)
                if taken is None:
                    raise ChannelLost('отчёт пришёл не целиком')
                if taken[0] == FRAME_DATA:
                    collected += taken[1]
            if len(collected) != expected:
                raise ChannelLost('отчёт пришёл с лишними байтами')
            return reply, collected
        finally:
            stream.close()

    @staticmethod
    def reply(reader, label, timeout):
        deadline = time.monotonic() + timeout
        while True:
            taken = reader.next(deadline)
            if taken is None:
                return None
            kind, payload = taken
            if kind != FRAME_CONTROL:
                continue
            try:
                message = json.loads(payload.decode('utf-8'))
            except (UnicodeDecodeError, ValueError):
                continue
            if isinstance(message, dict) and message.get('id') == label:
                return message


# Исполнитель ----------------------------------------------------------------

@dataclass
class Delivery:
    """Исход доставки: delivered, refused (ничего не ушло), unavailable, uncertain."""

    outcome: str
    code: str = ''
    message: str = ''
    detail: dict = field(default_factory=dict)


class GuestExecutor:
    def __init__(self, protocol):
        self.protocol = protocol

    def deliver(self, operation, task, session, assignment, nonce, not_after, cwd=None):
        message = {'op': operation, 'task_id': task['task_id'], 'nonce': nonce, 'session': session['name'],
                   'conversation': session['conversation'], 'not_after': not_after,
                   'assignment_bytes': len(assignment),
                   'assignment_sha256': hashlib.sha256(assignment).hexdigest()}
        if operation == 'task-create':
            message.update(title=session['label'], cwd=cwd)
        try:
            reply, _ = self.protocol.request(message, assignment)
        except ChannelUnavailable as problem:
            return Delivery('unavailable', 'channel', str(problem))
        except ChannelLost as problem:
            return Delivery('uncertain', 'channel', str(problem))
        if reply.get('ok'):
            return Delivery('delivered', detail=reply)
        outcome = 'refused' if reply.get('definite', True) else 'uncertain'
        return Delivery(outcome, str(reply.get('error')), str(reply.get('message', ''))[:300], reply)

    def status(self, task, session):
        reply, report = self.protocol.request({'op': 'task-status', 'task_id': task['task_id'],
                                               'session': session['name'],
                                               'conversation': session['conversation']})
        return reply, report

    def cancel(self, task, session, not_after):
        reply, _ = self.protocol.request({'op': 'task-cancel', 'task_id': task['task_id'],
                                          'session': session['name'], 'conversation': session['conversation'],
                                          'not_after': not_after})
        return reply

    def ping(self):
        """Только ping: отвечает ли служба и есть ли в ней поручения."""
        stream = self.protocol.open_stream()
        try:
            stream.write(Frames.control({'api': API, 'op': 'ping', 'id': 'ping-only'}))
            return self.protocol.reply(FrameReader(stream), 'ping-only', self.protocol.ping_timeout)
        finally:
            stream.close()

    def sessions(self, sessions):
        reply, _ = self.protocol.request({'op': 'task-sessions', 'sessions': [
            {'session': session['name'], 'conversation': session['conversation']} for session in sessions]})
        return reply
