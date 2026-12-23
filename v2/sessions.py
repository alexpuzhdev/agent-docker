"""Чтение списка живых сессий гостя через отдельный канал virtio-serial.

Канал существует только ради этого списка. Он не сеть: со стороны контейнера
это unix-сокет /guest/control.sock, со стороны гостя — символьное устройство
/dev/virtio-ports/atrice.control. Ни один байт отсюда не попадает в
пользовательскую serial-консоль: путь к serial.sock в этом модуле не
упоминается, и список можно обновлять, пока в консоли работает агент.

Контракт канала (версия api = 1):
  запрос  — одна строка JSON, перевод строки в конце;
  ответ   — одна строка JSON, перевод строки в конце;
  доступны hello, sessions и history с необязательной отметкой cursor.
  hello   — {"ok": true, "api": 1, "tmux": "3.5a" | null};
  sessions— {"ok": true, "api": 1, "sessions": [
              {"name": str, "created": int, "attached": bool, "command": str}]};
  history — {"ok": true, "api": 1, "liveKnown": bool, "history": [
              {"id": uuid, "cwd": str, "updated": int, "status":
               "live" | "finished" | "unknown", "session": str, "name": str}]}
            (добавка в рамках api 1; служба прежней сборки отвечает
            unknown-op, и это состояние unsupported, а не пустая история);
  отказ   — {"ok": false, "error": "no-tmux" | "unknown-op" | ...}.

Коды возврата различают причины, потому что подсказки для них разные:
  0 — список получен;
  2 — ошибка вызова;
  3 — канала нет: сокета не существует или подключиться не удалось;
  4 — ответ превысил предел размера;
  5 — ответ не прошёл проверку структуры;
  6 — ответа нет совсем: служба не запущена или не смогла открыть порт;
  7 — ответ начался, но не поместился в отведённый срок;
  8 — служба работает, но не имеет доступа к серверу tmux;
  9 — в образе гостя нет tmux.

Отдельно от пустого списка стоит разбор формата: если tmux что-то напечатал,
но ни одна строка не совпала с форматом, служба отвечает format-unparsed, и
это код 5. Пустой список означает именно отсутствие сессий.

Операция diagnose отвечает на другой вопрос: не «какие сессии», а «что именно
сейчас не так». Она показывает состояния по отдельности — старый образ без
канала, нет службы, нет tmux, служба не видит сокет, пустой список, живой
список, занятая консоль — и сама не падает ни на одном из них, потому что
показать их должен список, а не сообщение об ошибке. Код возврата diagnose —
0, если диагноз поставлен; состояние лежит в поле state.

Обычная serial-консоль ни от чего этого не зависит: она работает на любом
образе, и diagnose её не трогает. Занятость консоли определяется по тому же
файлу блокировки, что берёт console.py; ни её сокет, ни её журнал, ни tty
здесь не открываются и не записываются.

Срок единый: он отсчитывается монотонными часами от подключения до конца
ответа. Тайм-аут на каждом recv отдельно давал бы складываться задержкам —
ответ из фрагментов по 80 мс проходил бы при сроке 150 мс.
"""

import fcntl
import json
import os
import re
import socket
import sys
import time
from typing import ClassVar, Protocol

CONTROL_SOCKET = os.environ.get('AGENT_DOCKER_CONTROL_SOCK', '/guest/control.sock')
# Пределы намеренно малы: список сессий одного гостя короткий, а всё, что
# больше, означает неисправный или враждебный ответ, и читать его незачем.
REPLY_LIMIT = int(os.environ.get('AGENT_DOCKER_CONTROL_LIMIT', 65536))
DEADLINE = float(os.environ.get('AGENT_DOCKER_CONTROL_DEADLINE', 3))
SESSION_LIMIT = 256
FIELD_LIMIT = 256
API = 1
CONTROL = re.compile(r'[\x00-\x1f\x7f]')
# Файл блокировки пользовательской консоли — тот же, что берёт console.py.
# Это не консоль: ни её сокет, ни её журнал здесь не упоминаются.
CONSOLE_LOCK = os.environ.get('AGENT_DOCKER_CONSOLE_LOCK', '/guest/console.lock')
# Состояния подключения, которые диагностика показывает по отдельности.
# Подсказки для них разные, и ни одно не подменяет другое: «список пуст» — это
# не «служба не видит сокет», а «старый образ» — не «служба не отвечает».
HINTS = {
    'old-image': 'Образ гостя без канала сессий: живые сессии он показывать не умеет. '
                 'Обычная консоль по c работает — она есть на любом образе.',
    'no-service': 'Канал есть, но гостевая служба не ответила: она не запущена или не '
                  'смогла открыть порт. Причина видна в journalctl -u atrice-sessions.',
    'no-tmux': 'В образе гостя нет tmux: показывать живые сессии нечем. '
               'Обычная консоль по c при этом работает.',
    'no-permission': 'Служба не видит сокет tmux: она работает под другим UID или '
                     'каталог сокета ей закрыт. Живые сессии при этом могут быть.',
    'format-unparsed': 'Вывод tmux не разобран: ни одна строка не совпала с форматом. '
                       'Это не отсутствие сессий — живые сессии могут быть.',
    'slow': 'Ответ канала начался, но не поместился в отведённый срок.',
    'broken': 'Ответ канала не прошёл проверку: содержимому гостя доверять нельзя.',
    'empty': 'Канал работает, живых сессий нет.',
    'live': 'Канал работает, список сессий получен.',
}
# Коды отказов транспорта в состояния. Разбор формата и отказы службы идут не
# по кодам, а по полю error: код 5 общий для них и для испорченного ответа.
CODE_STATES = {3: 'no-service', 4: 'broken', 5: 'broken', 6: 'no-service',
               7: 'slow', 8: 'no-permission', 9: 'no-tmux'}
ERROR_STATES = {'no-tmux': 'no-tmux', 'no-permission': 'no-permission',
                'format-unparsed': 'format-unparsed'}


class Failure(Exception):
    """Отказ с кодом возврата.

    Причина нужна дважды: человеку — строкой в stderr и кодом возврата,
    диагностике — состоянием в отчёте. Поэтому отказ сначала поднимается
    исключением, а печатает его и завершает процесс только main.
    """

    def __init__(self, code, message):
        super().__init__(message)
        self.code = code
        self.message = message


def fail(code, message):
    raise Failure(code, message)


def expired(received):
    """Срок истёк: пустой ответ и начатый ответ — разные неисправности."""
    if received:
        fail(7, 'Ответ канала сессий не поместился в отведённый срок.')
    fail(6, 'Служба сессий не ответила: она не запущена или не смогла открыть порт.')


class SessionTransport(Protocol):
    @staticmethod
    def ask(operation: str | dict[str, str]) -> object: ...


class SessionChannel(SessionTransport):
    INCOMPLETE: ClassVar[dict[tuple[bool, bool], tuple[int, str]]] = {
        (False, False): (6, 'Служба сессий не ответила: она не запущена или не смогла открыть порт.'),
        (False, True): (5, 'Служба сессий ответила пустой строкой.'),
        (True, False): (5, 'Ответ канала сессий оборвался без перевода строки.'),
    }

    @staticmethod
    def ask(operation: str | dict[str, str]) -> object:
        """Один запрос и ответ с общим монотонным сроком для всех фрагментов."""
        if not os.path.exists(CONTROL_SOCKET):
            fail(3, 'Канал сессий не настроен: гость запущен без него. '
                    'Обновите образ и перезапустите гостя.')
        deadline_at = time.monotonic() + DEADLINE
        chunks = bytearray()
        with socket.socket(socket.AF_UNIX) as channel:
            try:
                channel.settimeout(max(deadline_at - time.monotonic(), 0.001))
                channel.connect(CONTROL_SOCKET)
                request = {'op': operation} if isinstance(operation, str) else operation
                channel.sendall((json.dumps(request) + '\n').encode())
                while b'\n' not in chunks:
                    left = deadline_at - time.monotonic()
                    if left <= 0:
                        expired(chunks)
                    channel.settimeout(left)
                    piece = channel.recv(4096)
                    if not piece:
                        break
                    chunks += piece
                    if len(chunks) > REPLY_LIMIT:
                        fail(4, 'Ответ канала сессий превысил предел размера.')
            except TimeoutError:
                expired(chunks)
            except OSError as error:
                fail(3, f'Канал сессий недоступен: {error}')
        line, terminator, _ = bytes(chunks).partition(b'\n')
        problem = SessionChannel.INCOMPLETE.get((bool(line.strip()), bool(terminator)))
        if problem:
            fail(*problem)
        try:
            return json.loads(line.decode('utf-8', 'strict'))
        except (UnicodeDecodeError, json.JSONDecodeError):
            fail(5, 'Ответ канала сессий не является строкой JSON.')


def text(value):
    """Приводит строковое поле к безопасному для терминала виду."""
    if not isinstance(value, str) or len(value) > FIELD_LIMIT:
        return None
    return CONTROL.sub(' ', value)


def validate(reply):
    """Проверяет структуру ответа: доверять содержимому гостя нельзя."""
    if not isinstance(reply, dict) or reply.get('api') != API:
        fail(5, 'Ответ канала сессий не соответствует версии контракта %d.' % API)
    if reply.get('ok') is not True:
        error = text(reply.get('error')) or 'неизвестная причина'
        if error == 'no-tmux':
            fail(9, 'В образе гостя нет tmux: живые сессии показать нечем.')
        if error == 'no-permission':
            fail(8, 'Служба сессий не видит сервер tmux: она работает под другим UID.')
        if error == 'format-unparsed':
            fail(5, 'Вывод tmux не разобран: ни одна строка не совпала с форматом. '
                    'Это не отсутствие сессий — живые сессии могут быть.')
        fail(5, 'Канал сессий ответил отказом: %s' % error)
    sessions = reply.get('sessions')
    if not isinstance(sessions, list) or len(sessions) > SESSION_LIMIT:
        fail(5, 'Ответ канала сессий не содержит пригодного списка.')
    checked = []
    for entry in sessions:
        if not isinstance(entry, dict):
            fail(5, 'Запись сессии не является объектом.')
        name = text(entry.get('name'))
        command = text(entry.get('command'))
        created = entry.get('created')
        attached = entry.get('attached')
        if not name or command is None:
            fail(5, 'У записи сессии нет имени или команды.')
        if not isinstance(created, int) or isinstance(created, bool) or created < 0:
            fail(5, 'Время создания сессии не является целым числом.')
        if not isinstance(attached, bool):
            fail(5, 'Признак подключения сессии не является логическим.')
        checked.append({'name': name, 'created': created,
                        'attached': attached, 'command': command})
    return checked


def console_state():
    """Занята ли пользовательская serial-консоль гостя.

    Берётся тот же файл блокировки, что и у console.py, и только он: ни сокет
    консоли, ни её журнал, ни tty здесь не открываются и не записываются.
    Файл не создаётся — его отсутствие означает, что консоль не открывали ни
    разу. Блокировка берётся неблокирующе и отпускается сразу; окно, в котором
    одновременный запуск консоли увидел бы её занятой, — доли миллисекунды, и
    консоль в этом случае просто скажет повторить.
    """
    try:
        descriptor = os.open(CONSOLE_LOCK, os.O_RDONLY)
    except FileNotFoundError:
        return 'free'
    except OSError:
        return 'unknown'
    try:
        try:
            fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            return 'busy'
        fcntl.flock(descriptor, fcntl.LOCK_UN)
        return 'free'
    finally:
        os.close(descriptor)


def report(state, collected, message=''):
    """Завершает отчёт диагностики: состояние, подсказка и подробность.

    Подсказка берётся по состоянию, а не из сообщения отказа: сообщение
    объясняет сбой разово, а подсказка говорит, что делать, и у каждого
    состояния она своя. Сообщение сохраняется отдельным полем detail, чтобы
    точная причина не терялась.
    """
    collected['state'] = state
    collected['hint'] = HINTS.get(state, 'Состояние канала неизвестно.')
    if message:
        collected['detail'] = message
    return collected


def diagnose():
    """Одна проверка подключения: каждое состояние показывается отдельно.

    Диагностика не падает ни на одном из них — её дело сказать, что именно не
    так, а не отказаться отвечать. Отдельно от канала стоит консоль: она
    работает на любом образе, и её занятость — тоже часть отчёта.
    """
    collected = {'api': API, 'tmux': None, 'socket': None, 'sessions': [],
                 'console': console_state()}
    # Канала нет совсем: гость запущен с образа, который его не умеет.
    if not os.path.exists(CONTROL_SOCKET):
        return report('old-image', collected)
    try:
        greeting = SessionChannel.ask('hello')
    except Failure as failure:
        return report(CODE_STATES.get(failure.code, 'broken'), collected,
                      failure.message)
    if not isinstance(greeting, dict) or greeting.get('api') != API:
        return report('broken', collected)
    # Поле socket необязательное: у службы прежней сборки его нет.
    collected['socket'] = text(greeting.get('socket'))
    if greeting.get('ok') is not True:
        return report(ERROR_STATES.get(text(greeting.get('error')), 'broken'),
                      collected)
    collected['tmux'] = text(greeting.get('tmux'))
    if collected['tmux'] is None:
        return report('no-tmux', collected)
    try:
        reply = SessionChannel.ask('sessions')
        if isinstance(reply, dict) and reply.get('ok') is not True:
            return report(ERROR_STATES.get(text(reply.get('error')), 'broken'),
                          collected)
        collected['sessions'] = validate(reply)
    except Failure as failure:
        return report(CODE_STATES.get(failure.code, 'broken'), collected,
                      failure.message)
    skipped = reply.get('skipped')
    if isinstance(skipped, int) and not isinstance(skipped, bool) and skipped > 0:
        collected['skipped'] = skipped
    return report('live' if collected['sessions'] else 'empty', collected)


# История разговоров (операция history). Её поля — единственное, что гость
# сообщает о прошлых разговорах: идентификатор, рабочий каталог, время, статус,
# сессия tmux живого и имя от пользователя. Каталог потом уходит в запуск
# claude --resume, поэтому запись с непечатным символом в нём отбрасывается
# целиком, а не чистится: подменённый каталог хуже пропущенной записи.
CONVERSATION_ID = re.compile(
    r'^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$')
TMUX_SESSION = re.compile(r'^[A-Za-z0-9][A-Za-z0-9-]{0,63}$')
HISTORY_STATUSES = ('live', 'finished', 'unknown')
# Предел пути — 1024 байта UTF-8, общий с гостем и с кадром управления.
PATH_LIMIT = 1024
HISTORY_HINTS = {
    'history': 'История разговоров получена из гостя.',
    'no-history': 'В госте ещё нет истории разговоров Claude.',
    'unsupported': 'Служба канала в госте прежней сборки и истории не отдаёт: '
                   'живые сессии видны, завершённые — нет. Обновите образ гостя.',
    'unreadable': 'Каталог истории Claude в госте есть, но служба не может его прочитать.',
}


def checked_history(entries):
    """Проверенные записи истории и число отброшенных."""
    if not isinstance(entries, list) or len(entries) > SESSION_LIMIT:
        fail(5, 'Ответ канала не содержит пригодной истории.')
    listed = []
    dropped = 0
    for entry in entries:
        if not isinstance(entry, dict):
            dropped += 1
            continue
        conversation = entry.get('id')
        cwd = entry.get('cwd')
        updated = entry.get('updated')
        status = entry.get('status')
        session = entry.get('session', '')
        name = text(entry.get('name', ''))
        if not isinstance(conversation, str) or not CONVERSATION_ID.match(conversation) or \
                not isinstance(cwd, str) or not cwd.startswith('/') or \
                len(cwd.encode('utf-8', 'surrogatepass')) > PATH_LIMIT or \
                CONTROL.search(cwd) or \
                not isinstance(updated, int) or isinstance(updated, bool) or updated < 0 or \
                status not in HISTORY_STATUSES or not isinstance(session, str) or \
                (session and not TMUX_SESSION.match(session)) or name is None:
            dropped += 1
            continue
        listed.append({'id': conversation, 'cwd': cwd, 'updated': updated,
                       'status': status, 'session': session if status == 'live' else '',
                       'name': name.strip()[:64]})
    return listed, dropped


class HistoryRequest:
    """Отсекает повтор первой страницы и некорректные отметки недоверенного гостя."""

    def __init__(self, cursor: str, channel: SessionTransport) -> None:
        self.channel = channel
        if cursor and not self.valid(cursor):
            fail(2, 'Некорректная отметка истории.')
        self.cursor = cursor

    @staticmethod
    def valid(value: object) -> bool:
        return isinstance(value, str) and bool(
            re.fullmatch(r'[0-9]{19}:', value[:20]) and CONVERSATION_ID.fullmatch(value[20:])
        )

    def payload(self) -> dict[str, str]:
        return {'op': 'history', 'cursor': self.cursor} if self.cursor else {'op': 'history'}

    def pagination(self, reply: dict[str, object]) -> dict[str, str]:
        if 'cursor' not in reply and self.cursor:
            return {'state': 'unsupported', 'hint': 'Обновите службу истории в госте.'}
        following = reply.get('nextCursor', '')
        backward = isinstance(following, str) and (not self.cursor or following < self.cursor)
        if reply.get('cursor', '') != self.cursor or (following != '' and not (self.valid(following) and backward)):
            fail(5, 'Ответ не соответствует запрошенной странице истории.')
        return {key: value for key, value in reply.items()
                if key in ('cursor', 'nextCursor') and isinstance(value, str)}

    def history_report(self) -> dict[str, object]:
        """Возвращает состояние истории в том числе при отказе канала."""
        collected: dict[str, object] = {'api': API, 'history': [], 'liveKnown': False}
        if not os.path.exists(CONTROL_SOCKET):
            collected['state'] = 'old-image'
            collected['hint'] = HINTS['old-image']
            return collected
        try:
            reply = self.channel.ask(self.payload())
        except Failure as failure:
            state = CODE_STATES.get(failure.code, 'broken')
            collected.update(state=state, hint=HINTS.get(state, ''), detail=failure.message)
            return collected
        if not isinstance(reply, dict) or reply.get('api') != API:
            collected.update(state='broken', hint=HINTS['broken'])
            return collected
        if reply.get('ok') is not True:
            error = text(reply.get('error')) or ''
            state = {'unknown-op': 'unsupported', 'no-tmux': 'unsupported',
                     'history-unreadable': 'unreadable'}.get(error, 'broken')
            collected.update(state=state, hint=HISTORY_HINTS.get(state) or HINTS['broken'])
            return collected
        try:
            paging = self.pagination(reply)
            if 'state' in paging:
                return {**collected, **paging}
            listed, dropped = checked_history(reply.get('history'))
            collected.update(paging)
        except Failure as failure:
            collected.update(state='broken', hint=HINTS['broken'], detail=failure.message)
            return collected
        skipped = reply.get('skipped')
        if isinstance(skipped, int) and not isinstance(skipped, bool) and skipped > 0:
            dropped += skipped
        collected['history'] = listed
        collected['liveKnown'] = reply.get('liveKnown') is True
        truncated = reply.get('truncated')
        if isinstance(truncated, int) and not isinstance(truncated, bool) and truncated > 0:
            collected['truncated'] = truncated
        if dropped:
            collected['skipped'] = dropped
        state = 'history' if listed or collected.get('nextCursor') else 'no-history'
        collected.update(state=state, hint=HISTORY_HINTS[state])
        return collected


def main():
    operation = sys.argv[1] if len(sys.argv) > 1 else 'sessions'
    if operation not in ('sessions', 'hello', 'diagnose', 'history'):
        fail(2, 'Канал принимает только sessions, hello, diagnose и history.')
    if operation == 'history':
        # Как и диагноз, отчёт об истории — успех при любом состоянии.
        page = HistoryRequest(sys.argv[2] if len(sys.argv) > 2 else '', SessionChannel())
        print(json.dumps(page.history_report(), ensure_ascii=False))
        return
    if operation == 'diagnose':
        # Диагноз поставлен — это успех, каким бы ни было состояние: показать
        # его должен список на хосте, а не код возврата.
        print(json.dumps(diagnose(), ensure_ascii=False))
        return
    reply = SessionChannel.ask(operation)
    if operation == 'hello':
        if not isinstance(reply, dict):
            fail(5, 'Ответ канала сессий должен быть объектом JSON.')
        validate({'api': reply.get('api'), 'ok': reply.get('ok'),
                  'error': reply.get('error'), 'sessions': []})
        tmux = text(reply.get('tmux')) if reply.get('tmux') is not None else None
        print(json.dumps({'api': API, 'tmux': tmux}, ensure_ascii=False))
        return
    listed = validate(reply)
    result = {'api': API, 'sessions': listed}
    # Необязательное поле: сколько строк tmux разобрать не удалось. Его может
    # не быть у службы прежней сборки, и тогда его просто нет в выводе.
    skipped = reply.get('skipped')
    if isinstance(skipped, int) and not isinstance(skipped, bool) and skipped > 0:
        result['skipped'] = skipped
    print(json.dumps(result, ensure_ascii=False))


if __name__ == '__main__':
    try:
        main()
    except Failure as failure:
        print(failure.message, file=sys.stderr)
        raise SystemExit(failure.code)
