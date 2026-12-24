"""Гостевая служба прямого входа в управляемую сессию Atrice.

Зачем она есть. Единственным путём в гостя была serial-консоль, и пока в ней
работает приложение или клиент tmux живой сессии, отправить туда что-либо
нельзя: байты ушли бы этому процессу как нажатия клавиш. Поэтому ни создать
сессию рядом, ни войти в уже живую при занятом serial было нечем. Служба даёт
второй, независимый терминальный путь: отдельный порт virtio-serial, свой pty
и свой клиент tmux. Serial-консоли она не касается вовсе.

Чего в ней нет намеренно. Произвольных команд: argv клиента фиксирован в коде,
из запроса берётся только имя сессии по контракту канала и размеры окна.
Оболочки нет — exec идёт списком аргументов. Сети нет структурно
(PrivateNetwork=yes), портов не публикуется, туннелей не открывается. Канал
списка сессий (atrice.control) не затрагивается и остаётся читающим: это
отдельный порт и отдельная служба, и включается она явным шагом оператора.

Протокол. Один порт — один поток, поэтому обе стороны обмениваются кадрами:
тип (1 байт), длина (4 байта, big-endian), содержимое. Типы: 1 — байты
терминала, 2 — типизированное управление строкой JSON, 3 — keepalive без
содержимого. Первым кадром хост присылает управление:

    {"api":1,"op":"open","session":"claude-<16 hex>","rows":40,"cols":120}
    {"api":1,"op":"ping"}

Новые операции — отдельные, чтобы служба прежней сборки отказала им до
запуска, а не выполнила как open, пропустив незнакомые поля:

    {"api":1,"op":"create","session":"claude-<16 hex>","conversation":"<uuid>","title":"..."}
    {"api":1,"op":"resume","session":"resume-<uuid>","resume":"<uuid>","cwd":"<каталог>"}

create и resume не пользуются new-session -A. Создание — new-session -d без
-A: занятое имя tmux отклоняет сам, одной операцией. Подключение —
attach-session без создания, и только к сессии, которой владеет разговор по
реестру Claude Code. Ответ ok уходит, лишь когда list-clients показал наш
клиент в этой сессии; иначе — отказ, без ложного ok. open сохраняет прежнее
поведение (-A) ради совместимости, кроме зарезервированных имён resume-<uuid>:
к ним open только подключается по точному идентификатору сессии. create отвечает полем applied — какие из
имени и ID установленный Claude принял; ping сообщает features.

Ответ — одна строка JSON: {"api":1,"ok":true,"session":...,"created":bool}
или {"api":1,"ok":false,"error":"..."}. Дальше идут кадры терминала, а в конце
служба присылает {"api":1,"event":"closed","status":N}. Во время работы хост
может прислать {"op":"resize","rows":R,"cols":C} и {"op":"detach"}.

Открытие идёт через tmux new-session -A: с тем же именем он подключается к
существующей сессии, а не создаёт вторую. Поэтому повторный запрос не плодит
случайных дублей. Служба подключается к серверу tmux, который запущен
отдельно под пользователем agent и создаёт процессы Claude.

Уход хоста. На порту virtio уход клиента изнутри гостя не виден, поэтому хост
присылает keepalive, а служба считает его пропажу уходом клиента: клиенту tmux
посылается SIGHUP, он отсоединяется, сессия и агент в ней остаются живы. Так же
обрабатывается явный detach. Следующий вход подключается к той же сессии.

Коды выхода: 13 — нет прав на порт, 14 — порта нет.
"""

import errno
import fcntl
import hashlib
import json
import os
import pty
import re
import select
import signal
import stat
import struct
import subprocess
import sys
import termios
import time
from collections.abc import Callable, Iterator
from typing import Any, ClassVar, NamedTuple, Protocol

PORT = os.environ.get('AGENT_DOCKER_SESSION_PORT', '/dev/virtio-ports/atrice.session')
# Сокет tmux тот же, что у агентов и у канала списка: служба не создаёт свой.
SOCKET_PATH = os.environ.get('AGENT_DOCKER_TMUX_SOCKET_PATH',
                             '/run/atrice/sessions/atrice')
TMUX = os.environ.get('AGENT_DOCKER_TMUX', 'tmux')
# Имя сессии — по контракту канала: ни точки, ни двоеточия, ни пробелов.
SESSION_NAME = re.compile(r'^[A-Za-z0-9][A-Za-z0-9-]{0,63}$')
API = 1
FRAME_DATA = 1
FRAME_CONTROL = 2
FRAME_KEEPALIVE = 3
CONTROL_LIMIT = 4096
DATA_LIMIT = 65536
# Сколько ждать keepalive, прежде чем считать клиента ушедшим.
CLIENT_TIMEOUT = float(os.environ.get('AGENT_DOCKER_SESSION_TIMEOUT', 5))
# Размеры окна: границы те же, что у консоли.
MIN_ROWS, MIN_COLS = 24, 80
MAX_ROWS, MAX_COLS = 1000, 1000


class Gone(Exception):
    """Хост ушёл: клиент tmux отсоединяется, сессия остаётся жить."""


class Replacement(Gone):
    """Новый запрос уже прочитан и ожидает обработки после отсоединения."""


def frame(kind, payload=b''):
    return struct.pack('>BI', kind, len(payload)) + payload


def control_frame(message):
    return frame(FRAME_CONTROL, json.dumps(message, ensure_ascii=False).encode())


class Port:
    """Кадры на одном непозиционируемом порту virtio.

    Порт открывается одним дескриптором: текстовый режим r+ строит
    BufferedRandom, которому нужен seek, и на таком устройстве это даёт
    io.UnsupportedOperation. Поэтому чтение идёт os.read без буферизации, а
    незавершённый кадр остаётся в буфере до следующего чтения.
    """

    def __init__(self, descriptor):
        self.descriptor = descriptor
        self.buffer = b''

    def send(self, data):
        """Пишет кадр, не зависая навсегда на неготовом порту.

        Ушедший хост на порту virtio не виден, и запись при отключённом
        клиенте может не приниматься. Обычная блокирующая запись оставляла
        службу висеть внутри сессии: она больше не отвечала на запросы, и
        повторный вход становился невозможен до перезапуска. Поэтому запись
        ограничена сроком: истёк — считаем, что хост ушёл.
        """
        deadline = time.monotonic() + CLIENT_TIMEOUT
        while data:
            left = deadline - time.monotonic()
            if left <= 0:
                raise Gone
            _, ready, _ = select.select([], [self.descriptor], [], left)
            if not ready:
                continue
            data = data[os.write(self.descriptor, data):]

    def send_report(self, reply: dict[str, Any], label: str | None, data: bytes) -> None:
        self.send(control_frame(dict(reply, api=API, id=label)))
        for start in range(0, len(data), DATA_LIMIT):
            self.send(frame(FRAME_DATA, data[start:start + DATA_LIMIT]))

    def fill(self):
        chunk = os.read(self.descriptor, 65536)
        if not chunk:
            raise Gone
        self.buffer += chunk

    def take(self):
        """Один разобранный кадр или None, если он ещё не пришёл целиком."""
        if len(self.buffer) < 5:
            return None
        kind, length = struct.unpack('>BI', self.buffer[:5])
        if length > DATA_LIMIT:
            raise Gone
        if len(self.buffer) < 5 + length:
            return None
        payload = self.buffer[5:5 + length]
        self.buffer = self.buffer[5 + length:]
        return kind, payload


def parsed(payload):
    """Типизированное управление: только объект JSON нашей версии."""
    if len(payload) > CONTROL_LIMIT:
        return None
    try:
        message = json.loads(payload.decode('utf-8', 'replace'))
    except ValueError:
        return None
    if not isinstance(message, dict):
        return None
    return message


def window(message):
    """Размеры окна из запроса, приведённые к разумным границам."""
    rows, cols = message.get('rows'), message.get('cols')
    if not isinstance(rows, int) or not isinstance(cols, int):
        return MIN_ROWS, MIN_COLS
    return (min(max(rows, MIN_ROWS), MAX_ROWS), min(max(cols, MIN_COLS), MAX_COLS))


def set_size(descriptor, rows, cols):
    try:
        fcntl.ioctl(descriptor, termios.TIOCSWINSZ, struct.pack('HHHH', rows, cols, 0, 0))
    except OSError:
        pass


def tmux_check(*arguments):
    """Ограниченная по времени проверка существующего сервера tmux."""
    try:
        result = subprocess.run(
            [TMUX, '-N', '-S', SOCKET_PATH, *arguments],
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=1,
        )
    except (OSError, subprocess.TimeoutExpired):
        return False
    return result.returncode == 0


# Возобновление завершённого разговора и создание именованной сессии — свои
# операции, resume и create, а не поля open: служба прежней сборки молча
# пропускала незнакомые поля и запускала новый разговор, теперь же на
# незнакомую операцию она отвечает отказом до запуска чего-либо.
#
# Хост называет только идентификатор и каталог из истории гостя. Гость
# подтверждает их сам и только по записи транскрипта: совпадения ключа
# каталога мало, разные пути (a.b и a-b) дают один ключ. Живость разговора
# подтверждает только реестр Claude Code; без него, при сбое опроса tmux или
# при занятом имени с неподтверждённой связью второй claude не запускается и
# к сессии не подключается.
CLAUDE_DIR = os.environ.get('AGENT_DOCKER_CLAUDE_DIR',
                            os.path.join(os.path.expanduser('~'), '.claude'))
PROC_DIR = os.environ.get('AGENT_DOCKER_PROC_DIR', '/proc')
CONVERSATION_ID = re.compile(
    r'^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$')
RESUME_PREFIX = 'resume-'
# Предел пути — 1024 байта UTF-8, общий для истории, хоста и кадра управления:
# с экранированием JSON такой путь занимает не больше 2048 байт и вместе с
# остальными полями помещается в кадр управления (4096 байт).
PATH_LIMIT = 1024
HEAD_LIMIT = 64 * 1024
RECORD_LIMIT = 64 * 1024
CONTROL_CHARS = re.compile(r'[\x00-\x1f\x7f]')
TMUX_ABSENT = ('no server running', 'no such file or directory')


def project_folder(cwd):
    """Каталог транскриптов Claude Code для рабочего каталога cwd."""
    return re.sub(r'[^A-Za-z0-9]', '-', cwd)


def storage(*parts):
    """Дескриптор каталога хранилища Claude; ссылки по пути не проходятся.

    Корень (~/.claude) открывается как есть, каждая часть ниже — с
    O_NOFOLLOW относительно предыдущей, поэтому подменённый ссылкой каталог
    не уводит чтение за пределы хранилища. None — каталога нет или он не
    каталог.
    """
    try:
        descriptor = os.open(CLAUDE_DIR, os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC)
    except OSError:
        return None
    for part in parts:
        try:
            child = os.open(part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC,
                            dir_fd=descriptor)
        except OSError:
            os.close(descriptor)
            return None
        os.close(descriptor)
        descriptor = child
    return descriptor


def read_regular(directory, name, limit):
    """Начало обычного файла, не больше limit байт; иначе None.

    O_NONBLOCK не даёт зависнуть на FIFO, O_NOFOLLOW — уйти по ссылке, а
    fstat отсекает всё, что не обычный файл. Дескриптор закрывается всегда.
    """
    try:
        descriptor = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC,
                             dir_fd=directory)
    except OSError:
        return None
    try:
        if not stat.S_ISREG(os.fstat(descriptor).st_mode):
            return None
        chunks = []
        left = limit
        while left > 0:
            piece = os.read(descriptor, min(left, 65536))
            if not piece:
                break
            chunks.append(piece)
            left -= len(piece)
        return b''.join(chunks)
    except OSError:
        return None
    finally:
        os.close(descriptor)


def process_alive(pid, started):
    """Жив ли процесс pid с этим временем запуска (как в sessions-responder)."""
    try:
        descriptor = os.open(os.path.join(PROC_DIR, str(pid), 'stat'),
                             os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC)
    except OSError:
        return False
    try:
        fields = os.read(descriptor, 4096).rsplit(b')', 1)[1].split()
    except (OSError, IndexError):
        return False
    finally:
        os.close(descriptor)
    return len(fields) > 19 and fields[19].decode('ascii', 'replace') == str(started)


def registry_place(conversation):
    """Где идёт разговор по реестру Claude Code.

    Возвращает пару (доступен ли реестр, место): место — имя сессии tmux,
    '' вне tmux или None, если разговор не идёт. Без реестра (прежняя версия
    Claude Code, ссылка вместо каталога) живость не подтверждается ничем.
    """
    available, place, _ = registry_owner(conversation)
    return available, place


def registry_owner(conversation):
    """То же, что registry_place, и pid живого процесса Claude из записи.

    Тройка (доступен ли реестр, место, pid): pid — None, если разговор не
    идёт. Формат записей прежний; имя сессии в записи — только её слова, а
    принадлежность процесса сессии проверяет owner_problem.
    """
    directory = storage('sessions')
    if directory is None:
        return False, None, None
    try:
        names = [entry.name for entry in os.scandir(directory)
                 if entry.name.endswith('.json') and entry.is_file(follow_symlinks=False)]
    except OSError:
        os.close(directory)
        return False, None, None
    try:
        for entry in names:
            content = read_regular(directory, entry, RECORD_LIMIT)
            try:
                record = json.loads(content) if content else None
            except ValueError:
                continue
            if not isinstance(record, dict) or record.get('sessionId') != conversation:
                continue
            pid = record.get('pid')
            if not isinstance(pid, int) or isinstance(pid, bool) or pid <= 0:
                continue
            if process_alive(pid, record.get('procStart')):
                place = record.get('tmux')
                return True, place.split(':', 1)[0] if isinstance(place, str) else '', pid
    finally:
        os.close(directory)
    return True, None, None


def parent_pid(pid):
    """pid родителя процесса pid или None, если процесса нет."""
    try:
        descriptor = os.open(os.path.join(PROC_DIR, str(pid), 'stat'),
                             os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC)
    except OSError:
        return None
    try:
        fields = os.read(descriptor, 4096).rsplit(b')', 1)[1].split()
        return int(fields[1])
    except (OSError, IndexError, ValueError):
        return None
    finally:
        os.close(descriptor)


# Сколько предков процесса проверять, поднимаясь к панели сессии.
ANCESTRY_LIMIT = 32


def pane_pids(target):
    """pid процессов панелей сессии с точным идентификатором target.

    None — опросить tmux не удалось или сессии уже нет.
    """
    try:
        result = subprocess.run([TMUX, '-N', '-S', SOCKET_PATH, 'list-panes', '-s', '-t', target,
                                 '-F', '#{pane_pid}'], capture_output=True, text=True, timeout=2,
                                env=tmux_environment(), stdin=subprocess.DEVNULL)
    except (OSError, subprocess.SubprocessError):
        return None
    if result.returncode != 0:
        return None
    pids = set()
    for line in result.stdout.split():
        if not line.isdigit():
            return None
        pids.add(int(line))
    return pids or None


def owner_problem(conversation, name, target):
    """Причина не считать разговор владельцем сессии target или None.

    Владелец доказывается не именем: живой процесс Claude из реестра должен
    быть процессом панели именно этой сессии (точный идентификатор tmux) или
    его потомком. Имя из записи реестра проверяется тоже, но само по себе
    ничего не доказывает: сессию под тем же именем могли заменить, а запись
    устареть. Непроверяемый владелец — отказ.
    """
    available, place, pid = registry_owner(conversation)
    if not available:
        return 'нельзя подтвердить владельца сессии ' + name + ': реестр Claude Code недоступен'
    if pid is None or place != name:
        return 'владелец сессии ' + name + ' не подтверждён реестром Claude Code'
    panes = pane_pids(target)
    if panes is None:
        return 'нельзя проверить владельца сессии ' + name + ': tmux не перечислил её панели'
    current = pid
    for _ in range(ANCESTRY_LIMIT):
        if current in panes:
            return None
        current = parent_pid(current)
        if current is None or current <= 1:
            break
    return 'владелец сессии ' + name + ' не подтверждён: разговор идёт не в ней'


def tmux_names():
    """Имена сессий на общем сокете; None — опрос не удался."""
    try:
        result = subprocess.run([TMUX, '-N', '-S', SOCKET_PATH, 'list-sessions', '-F',
                                 '#{session_name}'], capture_output=True, text=True, timeout=2,
                                env=dict(os.environ, LC_ALL='C', LANG='C'))
    except (OSError, subprocess.SubprocessError):
        return None
    if result.returncode != 0:
        problem = result.stderr.lower()
        return set() if any(mark in problem for mark in TMUX_ABSENT) else None
    return {line for line in result.stdout.splitlines() if line}


def path_problem(cwd):
    if not isinstance(cwd, str) or not cwd.startswith('/') or CONTROL_CHARS.search(cwd):
        return 'рабочий каталог разговора не подходит'
    if len(cwd.encode('utf-8', 'surrogatepass')) > PATH_LIMIT:
        return 'рабочий каталог разговора длиннее %d байт' % PATH_LIMIT
    return None


NAME_MAX = 255


def record_confirms(directory, conversation, cwd):
    """Есть ли в <conversation>.jsonl каталога запись с точно этими ID и cwd."""
    head = read_regular(directory, conversation + '.jsonl', HEAD_LIMIT)
    if not head:
        return False
    for line in head.split(b'\n'):
        if b'"cwd"' not in line:
            continue
        try:
            record = json.loads(line)
        except ValueError:
            continue
        if isinstance(record, dict) and record.get('sessionId') == conversation:
            return record.get('cwd') == cwd
    return False


def transcript_confirms(conversation, cwd):
    """Подтверждает ли транскрипт, что разговор conversation шёл в cwd.

    Нужна запись с точно этим sessionId и точно этим cwd в самом файле
    <conversation>.jsonl; ключ каталога только ускоряет поиск. Для глубокого
    cwd ключ длиннее допустимого имени (255 байт), и Claude Code хранит такой
    разговор в сокращённом каталоге, поэтому при неудаче быстрого пути файл
    ищется по точному ID во всех обычных каталогах проектов — тем же
    безопасным способом, что и история. Подтверждение должно быть одно.
    """
    folder = project_folder(cwd)
    if len(folder.encode()) <= NAME_MAX:
        directory = storage('projects', folder)
        if directory is not None:
            try:
                if record_confirms(directory, conversation, cwd):
                    return True
            finally:
                os.close(directory)
    projects = storage('projects')
    if projects is None:
        return False
    found = 0
    try:
        folders = [entry.name for entry in os.scandir(projects)
                   if entry.is_dir(follow_symlinks=False)]
        for name in folders:
            try:
                directory = os.open(name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW |
                                    os.O_CLOEXEC, dir_fd=projects)
            except OSError:
                continue
            try:
                if record_confirms(directory, conversation, cwd):
                    found += 1
            finally:
                os.close(directory)
    except OSError:
        return False
    finally:
        os.close(projects)
    return found == 1


class ResumeCheck:
    @staticmethod
    def resume_problem(name: str, conversation: str, cwd: str) -> tuple[str | None, bool]:
        if not isinstance(conversation, str) or not CONVERSATION_ID.match(conversation):
            return 'идентификатор разговора не подходит', False
        if name != RESUME_PREFIX + conversation:
            return 'имя сессии возобновления не совпадает с разговором', False
        problem = path_problem(cwd)
        if problem:
            return problem, False
        if not transcript_confirms(conversation, cwd):
            return 'разговор не подтверждён: в истории нет записи с этим идентификатором ' \
                   'и этим каталогом', False
        available, place = registry_place(conversation)
        if not available:
            return 'нельзя подтвердить, что разговор не идёт: реестр Claude Code недоступен', False
        names = tmux_names()
        if names is None:
            return 'не удалось опросить сессии tmux: идущий разговор не исключён', False
        if 'chat-' + conversation in names:
            return 'В консоли Atrice уже идёт ход этого разговора.', False
        if place is not None:
            if place == name and name in names:
                return None, True
            if place:
                return 'разговор уже идёт в сессии ' + place, False
            return 'разговор уже идёт вне сессий Atrice', False
        if name in names:
            return 'сессия ' + name + ' уже есть, а связь с разговором не подтверждена', False
        if not os.path.isdir(cwd):
            return 'рабочего каталога разговора больше нет: ' + cwd, False
        return None, False


resume_problem = ResumeCheck.resume_problem


# Имя и идентификатор новой сессии. Имя передаётся штатно, claude --name, а
# идентификатор — claude --session-id: так хост знает точный разговор с
# первой секунды. Оба флага передаются, только если установленный Claude Code
# их знает: незнакомый флаг уронил бы агента сразу после запуска.
CLAUDE = os.environ.get('AGENT_DOCKER_CLAUDE', 'claude')
TITLE_LIMIT = 48
_claude_flags = None


def claude_flags():
    """Флаги из claude --help; пустое множество, если справка не получена."""
    global _claude_flags
    if _claude_flags is None:
        try:
            result = subprocess.run([CLAUDE, '--help'], capture_output=True, text=True,
                                    timeout=10, stdin=subprocess.DEVNULL)
            text = result.stdout if result.returncode == 0 else ''
        except (OSError, subprocess.SubprocessError):
            text = ''
        _claude_flags = set(re.findall(r'(--[a-z][a-z-]+)', text))
    return _claude_flags


def title_problem(title):
    if not isinstance(title, str) or len(title) > TITLE_LIMIT or \
            CONTROL_CHARS.search(title) or title != title.strip():
        return 'имя сессии не подходит'
    return None


def new_agent(created, title):
    """Команда агента новой сессии и то, что из запроса применено.

    Флаг передаётся, только если установленный Claude его знает, и ответ
    говорит об этом прямо: не принятое имя или ID не выдаются за принятые.
    """
    flags = claude_flags()
    agent = ['claude']
    applied = {'id': False, 'name': False}
    if created and '--session-id' in flags:
        agent.append('--session-id=' + created)
        applied['id'] = True
    if title and '--name' in flags:
        # Через «=»: имя, начатое с дефиса, не примется за другой флаг.
        agent.append('--name=' + title)
        applied['name'] = True
    return agent, applied


def start_client(name, rows, cols):
    """Клиент tmux операции open на своём pty: argv фиксирован, оболочки нет.

    new-session -A подключается к сессии с этим именем, если она есть, и
    создаёт её, если нет. Так open работал всегда, и ради совместимости это
    поведение сохранено для обычных имён. Зарезервированные имена resume-,
    create и resume так не делают: см. create_detached и attach_client.
    """
    child, descriptor = pty.fork()
    if child == 0:                                    # pragma: no cover - в ребёнке
        try:
            os.environ['ATRICE_TMUX_SOCKET'] = SOCKET_PATH
            os.environ['TERM'] = os.environ.get('TERM') or 'xterm-256color'
            os.execvp(TMUX, [TMUX, '-N', '-S', SOCKET_PATH, 'new-session', '-A',
                             '-s', name, '--', 'claude'])
        finally:
            os._exit(127)
    set_size(descriptor, rows, cols)
    return child, descriptor


class Refused(Exception):
    """Запуск или подключение не состоялись: хосту уходит отказ, а не ok."""


# Сколько ждать, пока tmux покажет наш клиент подключённым к сессии.
CONFIRM_TIMEOUT = float(os.environ.get('AGENT_DOCKER_SESSION_CONFIRM', 3))


def tmux_environment():
    """Окружение служебных вызовов tmux: сообщения об ошибках — на C-локали."""
    return dict(client_environment(), LC_ALL='C', LANG='C')


def client_environment():
    """Окружение клиента, которым смотрят в сессию.

    Локаль остаётся службы: с LC_ALL=C настоящий tmux считает терминал
    клиента не-UTF-8 и вместо кириллицы рисует «_».
    """
    return dict(os.environ, ATRICE_TMUX_SOCKET=SOCKET_PATH,
                TERM=os.environ.get('TERM') or 'xterm-256color')


# Точный идентификатор сессии tmux: «$» и номер. Вход идёт по нему, а не по
# имени: имя могут освободить и занять заново, идентификатор — никогда.
SESSION_ID = re.compile(r'^\$[0-9]+$')


def create_detached(name, rows, cols, agent, cwd=None):
    """Создаёт сессию, не подключаясь к ней: new-session -d без -A.

    Проверка имени и создание здесь — одна операция tmux: если имя успели
    занять после проверок службы, tmux откажет сам, и к чужой сессии никто не
    подключится. Возвращает идентификатор созданной сессии: вход идёт именно
    в неё, даже если имя тем временем пересоздали.
    """
    arguments = [TMUX, '-N', '-S', SOCKET_PATH, 'new-session', '-d', '-P', '-F',
                 '#{session_id}', '-s', name, '-x', str(cols), '-y', str(rows)]
    if cwd:
        arguments += ['-c', cwd]
    try:
        result = subprocess.run(arguments + ['--', *agent], capture_output=True, text=True,
                                timeout=5, env=tmux_environment(), stdin=subprocess.DEVNULL)
    except (OSError, subprocess.SubprocessError):
        raise Refused('tmux не ответил на создание сессии ' + name)
    if result.returncode != 0:
        if 'duplicate session' in result.stderr:
            raise Refused('сессия ' + name + ' уже занята: подключение не выполнено')
        raise Refused('tmux не создал сессию ' + name)
    identifier = result.stdout.strip()
    if not SESSION_ID.match(identifier):
        raise Refused('tmux не сообщил идентификатор сессии ' + name)
    return identifier


def session_id(name):
    """Идентификатор живой сессии с точно этим именем.

    None — сессии нет, '' — опросить tmux не удалось. Имя сравнивается здесь,
    а не целью tmux: у команд с целью-панелью «=имя» разбирается как окно
    или панель, а не как сессия.
    """
    try:
        result = subprocess.run([TMUX, '-N', '-S', SOCKET_PATH, 'list-sessions', '-F',
                                 '#{session_id} #{session_name}'], capture_output=True,
                                text=True, timeout=2, env=tmux_environment(),
                                stdin=subprocess.DEVNULL)
    except (OSError, subprocess.SubprocessError):
        return ''
    if result.returncode != 0:
        return None if any(mark in result.stderr.lower() for mark in TMUX_ABSENT) else ''
    for line in result.stdout.splitlines():
        identifier, _, owner = line.partition(' ')
        if owner == name and SESSION_ID.match(identifier):
            return identifier
    return None


def clients(target):
    """Терминалы клиентов, подключённых к сессии target."""
    try:
        result = subprocess.run([TMUX, '-N', '-S', SOCKET_PATH, 'list-clients', '-t', target,
                                 '-F', '#{client_tty}'], capture_output=True, text=True,
                                timeout=2, env=tmux_environment())
    except (OSError, subprocess.SubprocessError):
        return set()
    return set(result.stdout.split()) if result.returncode == 0 else set()


def become_terminal(slave):
    """Делает slave управляющим терминалом и stdin/stdout/stderr процесса.

    То же, что os.login_tty, но без него: тот появился только в Python 3.11,
    а без управляющего терминала клиент tmux не запустится.
    """
    os.setsid()
    fcntl.ioctl(slave, termios.TIOCSCTTY, 0)
    for descriptor in (0, 1, 2):
        os.dup2(slave, descriptor)
    if slave > 2:
        os.close(slave)


# Код выхода ребёнка, если до запуска клиента tmux дело не дошло.
CLIENT_NOT_STARTED = 127


def attach_client(name, target, rows, cols):
    """Подключает клиент к существующей сессии: attach-session, без создания.

    target — точный идентификатор сессии. Успех подтверждает сам tmux: ответ
    ok уходит, только когда в list-clients этой сессии появился терминал
    нашего клиента. Исчезнувшая сессия, клиент, вышедший сразу, или
    неподтверждённое подключение — отказ; ранний выход клиента при живой
    сессии называется прямо, а не выдаётся за её пропажу.
    """
    master, slave = os.openpty()
    terminal = os.ttyname(slave)
    set_size(master, rows, cols)
    child = os.fork()
    if child == 0:                                    # pragma: no cover - в ребёнке
        try:
            os.close(master)
            become_terminal(slave)
            os.execvpe(TMUX, [TMUX, '-N', '-S', SOCKET_PATH, 'attach-session', '-t', target],
                       client_environment())
        finally:
            os._exit(CLIENT_NOT_STARTED)
    os.close(slave)
    deadline = time.monotonic() + CONFIRM_TIMEOUT
    while time.monotonic() < deadline:
        finished, status = os.waitpid(child, os.WNOHANG)
        if finished:
            os.close(master)
            code = os.waitstatus_to_exitcode(status)
            if code == CLIENT_NOT_STARTED:
                raise Refused('клиент tmux для сессии ' + name + ' не запустился')
            if not tmux_check('has-session', '-t', target):
                raise Refused('сессии ' + name + ' уже нет: подключаться не к чему')
            raise Refused('клиент tmux вышел, не подключившись к сессии %s (код %d)'
                          % (name, code))
        if terminal in clients(target):
            return child, master
        time.sleep(0.05)
    finish(child, master)
    raise Refused('tmux не подтвердил подключение к сессии ' + name)


def finish(child, descriptor):
    """Отсоединяет клиента, не касаясь сессии и работающего в ней агента.

    SIGHUP завершает именно клиента tmux: сессия tmux переживает уход своего
    клиента, поэтому агент продолжает работать, а следующий вход подключается
    к той же сессии.
    """
    try:
        os.kill(child, signal.SIGHUP)
    except OSError:
        pass
    deadline = time.monotonic() + 3
    status = None
    while time.monotonic() < deadline:
        finished, state = os.waitpid(child, os.WNOHANG)
        if finished:
            status = state
            break
        time.sleep(0.05)
    if status is None:
        try:
            os.kill(child, signal.SIGKILL)
        except OSError:
            pass
        status = os.waitpid(child, 0)[1]
    try:
        os.close(descriptor)
    except OSError:
        pass
    return os.waitstatus_to_exitcode(status) if status is not None else 0


def writable(descriptor, deadline):
    """Ждёт готовности pty к записи, не зависая навсегда.

    Клиент на том конце может перестать читать, и обычная запись в pty тогда
    блокируется без срока: служба замерла бы вместе с ним и не заметила ухода
    хоста. Истёкший срок означает заклинивший клиент — его отсоединяют, а
    сессия и работающий в ней агент остаются жить.
    """
    left = deadline - time.monotonic()
    if left <= 0:
        raise Gone
    _, ready, _ = select.select([], [descriptor], [], left)
    return bool(ready)


def send_to_client(descriptor, payload):
    deadline = time.monotonic() + CLIENT_TIMEOUT
    while payload:
        if not writable(descriptor, deadline):
            continue
        payload = payload[os.write(descriptor, payload):]


class TerminalRelay:
    @staticmethod
    def control(port: Port, payload: bytes) -> dict[str, Any] | None:
        message = parsed(payload)
        if not isinstance(message, dict):
            return None
        if message.get('op') in ('open', 'create', 'resume', 'owned', 'ping'):
            port.buffer = frame(FRAME_CONTROL, payload) + port.buffer
            raise Replacement
        return message

    @staticmethod
    def relay(port: Port, child: int, descriptor: int, terminal: 'ChatTerminal | None' = None) -> None:
        """Кадры порта и байты pty навстречу друг другу до ухода хоста."""
        seen = time.monotonic()
        partial = None
        while True:
            readable, _, _ = select.select([port.descriptor, descriptor], [], [], 1)
            now = time.monotonic()
            if port.descriptor in readable:
                port.fill()
                while True:
                    taken = port.take()
                    if taken is None:
                        if port.buffer:
                            partial = partial or now
                            if now - partial > CLIENT_TIMEOUT:
                                raise Gone
                        else:
                            partial = None
                        break
                    partial = None
                    kind, payload = taken
                    if kind == FRAME_CONTROL:
                        message = TerminalRelay.control(port, payload)
                        if message is None:
                            continue
                        seen = now
                        if message.get('op') == 'resize':
                            set_size(descriptor, *window(message))
                        elif message.get('op') == 'detach':
                            return
                        continue
                    seen = now
                    if kind == FRAME_DATA:
                        if terminal is not None and not terminal.exclusive():
                            return
                        send_to_client(descriptor, payload)
            if descriptor in readable:
                try:
                    data = os.read(descriptor, 65536)
                except OSError as error:
                    if error.errno in (errno.EIO, errno.EBADF):
                        raise Gone from error
                    raise
                if not data:
                    raise Gone
                port.send(frame(FRAME_DATA, data))
            if now - seen > CLIENT_TIMEOUT:
                raise Gone


relay = TerminalRelay.relay


# Поручения задач Atrice ------------------------------------------------------
#
# Хостовый сервис задач (v2/taskd) доставляет поручение рабочему Claude без
# открытого терминала и забирает отчёт. Отдельные операции на этом же порту,
# по одной на запрос, как create и resume:
#
#   task-create   новая управляемая сессия atr-<16 hex>: new-session -d без
#                 подключения клиента, claude --session-id --name --settings
#                 и короткая ссылка на поручение позиционным промптом;
#   task-deliver  поручение в существующую управляемую сессию, только если её
#                 хуки говорят idle: вставка ссылки (paste-buffer -p) и Enter;
#   task-status   маркеры задачи, отчёт (кадрами данных), жива ли сессия и
#                 что сообщили её хуки;
#   task-cancel   намерение отмены, Escape, если сессия занята этой задачей,
#                 и исход отмены; повтор после потерянного ответа Escape не
#                 шлёт, а отдаёт записанный исход или «неизвестно»;
#   task-sessions живость и состояние хуков нескольких управляемых сессий.
#
# Чего здесь нет намеренно. Текста от хоста в терминал: ссылка на поручение
# строится здесь из task_id по фиксированному шаблону, а само поручение
# приходит кадром данных и ложится файлом. Обычных сессий: доставка — только
# в сессии с именем atr-…, запущенные этой же операцией с хуками. Повторной
# доставки: каталог задачи создаётся один раз (mkdir), и вторая доставка того
# же task_id получает отказ task-exists с перечнем маркеров.
#
# Ввод в терминал (ссылка, Enter, Escape) адресуется одной зафиксированной
# панелью (её %id в tmux), а не именем сессии. Перед фиксацией и заново перед
# каждым вводом гость подтверждает владельца, как owner_problem для resume:
# живой процесс Claude с точным идентификатором разговора по реестру Claude
# Code — потомок процесса этой панели и стоит на переднем плане её терминала.
# Панель заменили, процесс сменился, Claude ушёл в фон или реестр молчит —
# ввода нет, отказ.
#
# Маркеры в каталоге задачи (TASK_ROOT/<task_id>/):
#   dispatch.json    намерение — пишется до запуска или вставки;
#   delivered.json   доставлено — после подтверждения tmux;
#   undelivered.json доставка не состоялась, в терминал ничего не ушло;
#   pasted.json      ссылка вставлена, но Enter не отправлен: владелец панели
#                    сменился между вставкой и Enter (решает оператор);
#   cancel-intent.json намерение отмены — пишется до Escape, один раз;
#   cancelled.json   исход отмены (escape: sent, not-needed, refused, failed);
#   report.json      отчёт рабочего (его пишет сам Claude).
# Только dispatch.json без двух других значит «неизвестно»: хост тогда не
# повторяет доставку сам, а отдаёт задачу оператору.
#
# not_after — срок годности запроса по часам хоста: запрос, застрявший в
# канале (порт занят интерактивным входом), после срока не исполняется.
TASK_ROOT = os.environ.get('AGENT_DOCKER_TASK_ROOT', '/var/lib/atrice/tasks')
TASK_STATE = os.environ.get('AGENT_DOCKER_TASK_STATE', '/run/atrice/tasks')
TASK_SETTINGS = os.environ.get('AGENT_DOCKER_TASK_SETTINGS', '/usr/local/lib/atrice/task-settings.json')
TASK_HOME = os.environ.get('AGENT_DOCKER_TASK_HOME', '/home/agent')
TASK_ID = re.compile(r'^tsk_[0-9A-HJKMNP-TV-Z]{26}$')
MANAGED_NAME = re.compile(r'^atr-[0-9a-f]{16}$')
NONCE = re.compile(r'^[0-9a-f]{32}$')
TASK_OPERATIONS = ('task-create', 'task-deliver', 'task-status', 'task-cancel', 'task-sessions')
TASK_FLAGS = ('--session-id', '--name', '--settings')
ASSIGNMENT_LIMIT = 32 * 1024
TASK_REPORT_LIMIT = 256 * 1024
MARKER_LIMIT = 4096
DATA_WAIT = 5
TASK_ROWS, TASK_COLS = 50, 160
TASK_PANE_FIELDS = ('session_id', 'session_name', 'pane_id', 'pane_pid', 'pane_tty', 'pane_in_mode',
                    'pane_dead', 'window_panes')
TASK_PANE_SEPARATOR = '|@|'
TASK_PANE_FORMAT = TASK_PANE_SEPARATOR.join(f'#{{{name}}}' for name in TASK_PANE_FIELDS)
TMUX_PANE_ID = re.compile(r'%[0-9]+')
TMUX_SESSION_ID = re.compile(r'\$[0-9]+')
# Сколько предков процесса Claude проверять, поднимаясь к процессу панели.
TASK_ANCESTRY_LIMIT = 32


class TaskRefused(Exception):
    """Отказ операции задачи с машинным кодом; definite — в терминал ничего не ушло."""

    def __init__(self, code, message, definite=True, **extra):
        super().__init__(message)
        self.code, self.message, self.definite, self.extra = code, message, definite, extra


class TaskSpool:
    """Каталог поручений в госте: ссылка на поручение, файлы и маркеры задачи.

    Все открытия — без прохода по ссылкам; маркеры пишутся атомарно.
    """

    @staticmethod
    def available():
        return os.path.isdir(TASK_ROOT) and os.path.isfile(TASK_SETTINGS)

    @staticmethod
    def pointer(task_id):
        folder = '%s/%s' % (TASK_ROOT, task_id)
        return ('Поручение %s. Прочитай %s/assignment.md и выполни его. Отчёт сдай файлом '
                '%s/report.json строго по описанию из поручения.' % (task_id, folder, folder))

    @staticmethod
    def open_directory(path, name=None):
        """Каталог без прохода по ссылкам: корень как есть, подкаталог — O_NOFOLLOW."""
        flags = os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC
        root = os.open(path, flags)
        if name is None:
            return root
        try:
            return os.open(name, flags | os.O_NOFOLLOW, dir_fd=root)
        finally:
            os.close(root)

    @staticmethod
    def write_file(directory, name, data, exclusive=True):
        """Новый файл в каталоге: временный, fsync и переименование (O_NOFOLLOW)."""
        temporary = '.%s.%d.tmp' % (name, os.getpid())
        descriptor = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC,
                             0o640, dir_fd=directory)
        try:
            os.write(descriptor, data)
            os.fsync(descriptor)
        finally:
            os.close(descriptor)
        if exclusive:
            try:
                os.link(temporary, name, src_dir_fd=directory, dst_dir_fd=directory)
            finally:
                os.unlink(temporary, dir_fd=directory)
        else:
            os.rename(temporary, name, src_dir_fd=directory, dst_dir_fd=directory)

    @staticmethod
    def write_marker(directory, name, **fields):
        try:
            TaskSpool.write_file(directory, name, json.dumps(dict(fields, at=round(time.time(), 3))).encode())
            return True
        except FileExistsError:
            return False

    @staticmethod
    def read_marker(directory, name):
        data = read_regular(directory, name, MARKER_LIMIT)
        if data is None:
            return None
        try:
            value = json.loads(data.decode('utf-8'))
        except (UnicodeDecodeError, ValueError):
            return {'unreadable': True}
        return value if isinstance(value, dict) else {'unreadable': True}

    @staticmethod
    def markers(directory):
        return {name: TaskSpool.read_marker(directory, name + '.json')
                for name in ('dispatch', 'delivered', 'undelivered', 'pasted', 'cancel-intent', 'cancelled')}

    @staticmethod
    def working_directory(cwd):
        """Рабочий каталог новой сессии: существующий каталог внутри TASK_HOME."""
        problem = path_problem(cwd) if isinstance(cwd, str) and TaskRequest.encodable(cwd) else \
            'рабочий каталог не подходит'
        if problem:
            raise TaskRefused('bad-request', problem)
        real = os.path.realpath(cwd)
        home = os.path.realpath(TASK_HOME)
        if not (real == home or real.startswith(home + os.sep)) or not os.path.isdir(real):
            raise TaskRefused('bad-cwd', 'рабочий каталог вне %s или его нет' % TASK_HOME)
        return real

    @staticmethod
    def create_folder(task_id):
        """Создаёт каталог задачи; существующий — отказ с его маркерами."""
        try:
            root = TaskSpool.open_directory(TASK_ROOT)
        except OSError:
            raise TaskRefused('no-spool', 'нет каталога поручений %s' % TASK_ROOT) from None
        try:
            try:
                os.mkdir(task_id, 0o750, dir_fd=root)
            except FileExistsError:
                folder = os.open(task_id, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC, dir_fd=root)
                try:
                    markers = TaskSpool.markers(folder)
                finally:
                    os.close(folder)
                raise TaskRefused('task-exists', 'поручение %s уже было: повторно не доставляется' % task_id,
                                  markers=markers) from None
            return os.open(task_id, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC, dir_fd=root)
        finally:
            os.close(root)


class TaskRequest:
    """Запрос операции задачи от хоста: поля по контракту, срок годности, кадр поручения."""

    @staticmethod
    def encodable(value):
        """Строка, которую можно записать в UTF-8 (без непарных суррогатов)."""
        try:
            value.encode('utf-8')
        except UnicodeEncodeError:
            return False
        return True

    @staticmethod
    def fields(message, *names):
        """Поля запроса задачи по контракту; любое негодное — отказ до действий."""
        checks = {'task_id': TASK_ID, 'nonce': NONCE, 'session': MANAGED_NAME, 'conversation': CONVERSATION_ID}
        values = []
        for name in names:
            value = message.get(name)
            # fullmatch: «$» в match пропустил бы завершающий перевод строки.
            if not isinstance(value, str) or not checks[name].fullmatch(value):
                raise TaskRefused('bad-request', 'поле %s не подходит' % name)
            values.append(value)
        return values

    @staticmethod
    def check_fresh(message):
        not_after = message.get('not_after')
        if not isinstance(not_after, (int, float)) or isinstance(not_after, bool):
            raise TaskRefused('bad-request', 'нет not_after')
        if time.time() > not_after:
            raise TaskRefused('expired', 'срок запроса истёк: он пролежал в канале и не исполняется')

    @staticmethod
    def read_data(port, expected, digest):
        """Кадр данных с поручением: длина и sha256 из управления должны совпасть."""
        if not isinstance(expected, int) or not 0 < expected <= ASSIGNMENT_LIMIT or \
                not isinstance(digest, str) or len(digest) != 64:
            raise TaskRefused('bad-request', 'размер или sha256 поручения не подходят')
        deadline = time.monotonic() + DATA_WAIT
        while True:
            taken = port.take()
            if taken is not None:
                break
            left = deadline - time.monotonic()
            if left <= 0 or not select.select([port.descriptor], [], [], left)[0]:
                raise TaskRefused('bad-request', 'поручение не пришло')
            port.fill()
        kind, payload = taken
        port.data_taken = True
        if kind != FRAME_DATA or len(payload) != expected or hashlib.sha256(payload).hexdigest() != digest:
            raise TaskRefused('bad-request', 'поручение пришло не целиком или искажено')
        try:
            payload.decode('utf-8')
        except UnicodeDecodeError:
            raise TaskRefused('bad-request', 'поручение не в UTF-8') from None
        return payload

    @staticmethod
    def drain_data(port, message):
        """Отказ до чтения поручения: его кадр данных вычитывается, чтобы не остаться в потоке."""
        if not isinstance(message.get('assignment_bytes'), int):
            return
        deadline = time.monotonic() + 1
        while port.take() is None:
            left = deadline - time.monotonic()
            if left <= 0 or not select.select([port.descriptor], [], [], left)[0]:
                return
            try:
                port.fill()
            except Gone:
                return


class HookStates:
    """Состояние управляемых сессий по их хукам (/run/atrice/tasks/<разговор>.json)."""

    @staticmethod
    def read(conversation):
        """Что последним сообщили хуки сессии; None — сообщений не было."""
        if not CONVERSATION_ID.fullmatch(conversation or ''):
            return None
        try:
            directory = TaskSpool.open_directory(TASK_STATE)
        except OSError:
            return None
        try:
            value = TaskSpool.read_marker(directory, conversation + '.json')
        finally:
            os.close(directory)
        if not value or value.get('unreadable'):
            return value
        return {key: value[key] for key in ('state', 'event', 'at', 'task', 'notification', 'pending', 'foreign')
                if key in value}

    @staticmethod
    def mark_busy(conversation, task_id, pending=True):
        """Сессия занята этим поручением, пока её хук не сообщит иное.

        pending=True (доставка в существующую сессию): ссылка уходит, хода по ней
        ещё не было, и запоздавшие Stop и idle_prompt прежнего хода состояние не
        перекрывают. У новой сессии прежнего хода нет, pending не ставится.
        Если хук уже сообщил о ходе по этой задаче, его запись не затирается.
        """
        try:
            with HookStateLock() as state:
                current = state.read(conversation)
                if current.get('task') == task_id and current.get('event') not in (None, 'delivered'):
                    return
                entry = {'state': 'busy', 'event': 'delivered', 'at': round(time.time(), 3), 'task': task_id}
                if pending:
                    entry['pending'] = True
                state.write(conversation, entry)
        except OSError:
            pass

    @staticmethod
    def restore(conversation, task_id, previous):
        """Вернуть прежнее состояние, если доставка определённо не состоялась.

        Только если в файле всё ещё запись этой доставки: событие хука, пришедшее
        тем временем, важнее.
        """
        try:
            with HookStateLock() as state:
                current = state.read(conversation)
                if current.get('event') == 'delivered' and current.get('task') == task_id:
                    state.write(conversation, previous)
        except OSError:
            pass


class TaskTmux:
    """Обращения службы задач к общему серверу tmux."""

    @staticmethod
    def run(*arguments):
        try:
            result = subprocess.run([TMUX, '-N', '-S', SOCKET_PATH, *arguments], capture_output=True,
                                    timeout=5, env=tmux_environment(), stdin=subprocess.DEVNULL)
        except (OSError, subprocess.SubprocessError):
            return False
        return result.returncode == 0

    @staticmethod
    def alive(name):
        return tmux_check('has-session', '-t', '=' + name)

    @staticmethod
    def panes(target):
        """Панели сессии или одна панель: target — «=имя» (list-panes -s) или %id.

        Список словарей TASK_PANE_FIELDS; [] — сессии или панели нет; None —
        опросить tmux не удалось.
        """
        if TMUX_PANE_ID.fullmatch(target):
            arguments = ['display-message', '-p', '-t', target, TASK_PANE_FORMAT]
        else:
            arguments = ['list-panes', '-s', '-t', target, '-F', TASK_PANE_FORMAT]
        try:
            result = subprocess.run([TMUX, '-N', '-S', SOCKET_PATH, *arguments], capture_output=True, text=True,
                                    timeout=5, env=tmux_environment(), stdin=subprocess.DEVNULL)
        except (OSError, subprocess.SubprocessError):
            return None
        if result.returncode != 0:
            problem = result.stderr.lower()
            gone = any(mark in problem for mark in TMUX_ABSENT + ("can't find", 'not found'))
            return [] if gone else None
        lines = result.stdout.splitlines()
        if TMUX_PANE_ID.fullmatch(target) and (
                not lines or lines[0].split(TASK_PANE_SEPARATOR)[2:3] != [target]):
            # display-message по исчезнувшему %id отвечает кодом 0 и пустыми полями.
            return []
        panes = []
        for line in lines:
            values = line.split(TASK_PANE_SEPARATOR)
            if len(values) != len(TASK_PANE_FIELDS):
                return None
            pane = dict(zip(TASK_PANE_FIELDS, values))
            if not (TMUX_SESSION_ID.fullmatch(pane['session_id']) and TMUX_PANE_ID.fullmatch(pane['pane_id'])
                    and pane['pane_pid'].isdigit()):
                return None
            panes.append(pane)
        return panes


class PaneOwner:
    """Владелец панели управляемой сессии: живой Claude разговора на переднем плане её терминала."""

    @staticmethod
    def process_fields(pid):
        """Поля /proc/<pid>/stat после имени: [1] ppid, [2] pgrp, [4] tty_nr, [5] tpgid,
        [19] время запуска; None — процесса нет."""
        try:
            descriptor = os.open(os.path.join(PROC_DIR, str(pid), 'stat'),
                                 os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC)
        except OSError:
            return None
        try:
            fields = os.read(descriptor, 4096).rsplit(b')', 1)[1].decode('ascii', 'replace').split()
        except (OSError, IndexError):
            return None
        finally:
            os.close(descriptor)
        return fields if len(fields) > 19 else None

    @staticmethod
    def conversation_process(conversation):
        """Живой процесс разговора по реестру Claude Code: (доступен ли реестр, pid, место tmux).

        pid — None, если живого процесса нет или живых записей с этим разговором
        больше одной: тогда владелец неоднозначен. Место — поле tmux записи (до
        двоеточия) или None: Claude Code 2.1.326 вне окружения tmux его не пишет,
        поэтому решает не оно, а связь процесса с панелью.
        """
        directory = storage('sessions')
        if directory is None:
            return False, None, None
        try:
            names = [entry.name for entry in os.scandir(directory)
                     if entry.name.endswith('.json') and entry.is_file(follow_symlinks=False)]
        except OSError:
            os.close(directory)
            return False, None, None
        found = []
        try:
            for entry in names:
                content = read_regular(directory, entry, RECORD_LIMIT)
                try:
                    record = json.loads(content) if content else None
                except ValueError:
                    continue
                if not isinstance(record, dict) or record.get('sessionId') != conversation:
                    continue
                pid = record.get('pid')
                if not isinstance(pid, int) or isinstance(pid, bool) or pid <= 1:
                    continue
                if process_alive(pid, record.get('procStart')):
                    place = record.get('tmux')
                    found.append((pid, place.split(':', 1)[0] if isinstance(place, str) else None))
        finally:
            os.close(directory)
        if len({pid for pid, _ in found}) != 1:
            return True, None, None
        return True, found[0][0], found[0][1]

    @staticmethod
    def problem(conversation, name, pane):
        """(код, причина) не вводить в панель pane от имени conversation, или None.

        Коды: pane-busy — временное состояние панели (режим прокрутки или
        копирования: Escape и вставка ушли бы tmux, а не Claude); pane-state — не
        одна панель или её процесс завершён; owner-unconfirmed — владелец не
        подтверждён.

        Владелец доказывается процессом, а не именем: живой Claude этого
        разговора по реестру — потомок процесса панели и на переднем плане её
        терминала (его группа — группа переднего плана, терминал — терминал
        панели). Любая непроверяемая часть — отказ.
        """
        if pane['session_name'] != name or pane['window_panes'] != '1':
            return 'pane-state', 'в сессии %s не одна панель' % name
        if pane['pane_dead'] != '0':
            return 'pane-state', 'процесс панели сессии %s завершён' % name
        if pane['pane_in_mode'] != '0':
            return 'pane-busy', 'панель сессии %s в режиме прокрутки или копирования' % name
        available, pid, place = PaneOwner.conversation_process(conversation)
        if not available:
            return 'owner-unconfirmed', 'нельзя подтвердить владельца сессии %s: реестр Claude Code недоступен' % name
        if pid is None:
            return 'owner-unconfirmed', ('реестр Claude Code не называет единственный живой процесс разговора '
                                         'сессии %s' % name)
        if place is not None and place != name:
            return 'owner-unconfirmed', 'по реестру разговор идёт не в сессии %s' % name
        pane_pid = int(pane['pane_pid'])
        current, chain = pid, False
        for _ in range(TASK_ANCESTRY_LIMIT):
            if current == pane_pid:
                chain = True
                break
            fields = PaneOwner.process_fields(current)
            if fields is None or not fields[1].isdigit() or int(fields[1]) <= 1:
                break
            current = int(fields[1])
        if not chain:
            return 'owner-unconfirmed', 'процесс разговора не принадлежит панели сессии %s' % name
        fields = PaneOwner.process_fields(pid)
        try:
            terminal = os.stat(pane['pane_tty']).st_rdev if pane['pane_tty'].startswith('/dev/') else None
        except OSError:
            terminal = None
        if fields is None or terminal is None or not fields[4].lstrip('-').isdigit() \
                or int(fields[4]) != terminal or fields[2] != fields[5]:
            return 'owner-unconfirmed', 'Claude сессии %s не на переднем плане её панели' % name
        return None

    @staticmethod
    def bind(name, conversation):
        """Фиксирует единственную панель управляемой сессии с подтверждённым владельцем.

        Дальше весь ввод идёт по её %id; перед каждым вводом — pane_unchanged.
        """
        panes = TaskTmux.panes('=' + name)
        if panes is None:
            raise TaskRefused('tmux', 'не удалось опросить панели сессии %s' % name)
        if not panes:
            raise TaskRefused('session-gone', 'сессии %s нет' % name)
        if len(panes) != 1:
            raise TaskRefused('pane-state', 'в сессии %s не одна панель' % name)
        problem = PaneOwner.problem(conversation, name, panes[0])
        if problem:
            raise TaskRefused(*problem)
        return panes[0]

    @staticmethod
    def unchanged(pane, name, conversation):
        """(код, причина) не вводить в зафиксированную панель сейчас, или None.

        Та же панель (%id), той же сессии ($id), с тем же процессом и терминалом,
        и владелец подтверждается заново.
        """
        current = TaskTmux.panes(pane['pane_id'])
        if current is None:
            # Сбой опроса — не смена владельца: ввода нет, сессия не помечается.
            return 'tmux', 'tmux не ответил при перепроверке панели сессии %s' % name
        if not current:
            return 'owner-unconfirmed', 'панели %s сессии %s больше нет' % (pane['pane_id'], name)
        current = current[0]
        for key in ('session_id', 'session_name', 'pane_pid', 'pane_tty'):
            if current[key] != pane[key]:
                return 'owner-unconfirmed', 'панель сессии %s заменена после проверки' % name
        return PaneOwner.problem(conversation, name, current)


class TaskOperations:
    """Операции task-* гостевой службы: одна операция — один ответ управлением."""

    @staticmethod
    def create(port, message):
        task_id, nonce, name, conversation = TaskRequest.fields(message, 'task_id', 'nonce', 'session', 'conversation')
        title = message.get('title')
        if not isinstance(title, str) or not TaskRequest.encodable(title) or title_problem(title):
            raise TaskRefused('bad-request', 'имя сессии не подходит')
        cwd = TaskSpool.working_directory(message.get('cwd'))
        TaskRequest.check_fresh(message)
        assignment = TaskRequest.read_data(port, message.get('assignment_bytes'), message.get('assignment_sha256'))
        missing = [flag for flag in TASK_FLAGS if flag not in claude_flags()]
        if missing:
            raise TaskRefused('flags-missing', 'установленный Claude не знает %s' % ', '.join(missing))
        names = tmux_names()
        if names is None:
            raise TaskRefused('tmux', 'не удалось опросить сессии tmux')
        if name in names:
            raise TaskRefused('session-exists', 'сессия %s уже есть' % name)
        folder = TaskSpool.create_folder(task_id)
        try:
            TaskSpool.write_file(folder, 'assignment.md', assignment)
            TaskSpool.write_marker(folder, 'dispatch.json', task_id=task_id, nonce=nonce, session=name, op='create')
            agent = ['claude', '--session-id=' + conversation, '--name=' + title, '--settings=' + TASK_SETTINGS,
                     TaskSpool.pointer(task_id)]
            try:
                create_detached(name, TASK_ROWS, TASK_COLS, agent, cwd)
            except Refused as problem:
                TaskSpool.write_marker(folder, 'undelivered.json', task_id=task_id, nonce=nonce, reason=str(problem))
                raise TaskRefused('tmux', str(problem)) from None
            HookStates.mark_busy(conversation, task_id, pending=False)
            if not TaskTmux.alive(name):
                # Сессия закрылась сразу: агент не запустился, но и поручения не получил.
                TaskSpool.write_marker(folder, 'undelivered.json', task_id=task_id, nonce=nonce,
                                       reason='сессия сразу закрылась')
                raise TaskRefused('agent-exited', 'агент новой сессии сразу завершился')
            TaskSpool.write_marker(folder, 'delivered.json', task_id=task_id, nonce=nonce, session=name)
        finally:
            os.close(folder)
        return {'delivered': True, 'session': name}

    @staticmethod
    def deliver(port, message):
        task_id, nonce, name, conversation = TaskRequest.fields(message, 'task_id', 'nonce', 'session', 'conversation')
        TaskRequest.check_fresh(message)
        assignment = TaskRequest.read_data(port, message.get('assignment_bytes'), message.get('assignment_sha256'))
        # Панель и владелец — до каталога задачи: при отказе в госте ничего не остаётся.
        pane = PaneOwner.bind(name, conversation)
        state = HookStates.read(conversation)
        if not state or state.get('state') != 'idle':
            raise TaskRefused('session-busy', 'сессия %s не свободна по её хукам' % name,
                              hook=state or {'state': 'unknown'})
        folder = TaskSpool.create_folder(task_id)
        try:
            TaskSpool.write_file(folder, 'assignment.md', assignment)
            TaskSpool.write_marker(folder, 'dispatch.json', task_id=task_id, nonce=nonce, session=name, op='deliver',
                         pane=pane['pane_id'])
            buffer = 'atrice-' + task_id
            HookStates.mark_busy(conversation, task_id)

            def undelivered(reason, code, message):
                TaskTmux.run('delete-buffer', '-b', buffer)
                TaskSpool.write_marker(folder, 'undelivered.json', task_id=task_id, nonce=nonce, reason=reason)
                HookStates.restore(conversation, task_id, state)
                return TaskRefused(code, message, folder_created=True)

            # Текст ссылки — аргументом set-buffer, строится здесь из task_id: файл
            # по пути рабочий (тот же пользователь) мог бы подменить своим текстом.
            if not TaskTmux.run('set-buffer', '-b', buffer, '--', TaskSpool.pointer(task_id)):
                raise undelivered('set-buffer', 'tmux', 'tmux не принял ссылку на поручение')
            problem = PaneOwner.unchanged(pane, name, conversation)
            if problem:
                code = problem[0] if problem[0] != 'owner-unconfirmed' else 'owner-changed'
                raise undelivered(code, code, problem[1] + ': ссылка не вставлена')
            if not TaskTmux.run('paste-buffer', '-p', '-d', '-b', buffer, '-t', pane['pane_id']):
                raise undelivered('paste-buffer', 'tmux', 'tmux не вставил ссылку в сессию')
            time.sleep(0.3)
            problem = PaneOwner.unchanged(pane, name, conversation)
            if problem:
                # Ссылка вставлена в строку ввода проверенного владельца, но не
                # отправлена: хода нет, Enter в сменившуюся панель не уходит. Это
                # не undelivered — ссылка в терминале есть, и любой Enter человека
                # её отправит; хук остаётся busy, сессия ждёт оператора.
                TaskSpool.write_marker(folder, 'pasted.json', task_id=task_id, nonce=nonce, reason=problem[0])
                raise TaskRefused('owner-changed', problem[1] + ': ссылка вставлена, Enter не отправлен', pasted=True,
                                  folder_created=True)
            if not TaskTmux.run('send-keys', '-t', pane['pane_id'], 'Enter'):
                # Ссылка уже в строке ввода, но не отправлена: исход неизвестен.
                raise TaskRefused('partial', 'ссылка вставлена, Enter не отправлен', definite=False)
            TaskSpool.write_marker(folder, 'delivered.json', task_id=task_id, nonce=nonce, session=name,
                                   pane=pane['pane_id'])
        finally:
            os.close(folder)
        return {'delivered': True, 'session': name}

    @staticmethod
    def status(port, message):
        task_id, name, conversation = TaskRequest.fields(message, 'task_id', 'session', 'conversation')
        reply = {'alive': TaskTmux.alive(name), 'hook': HookStates.read(conversation), 'exists': False,
                 'markers': {}, 'report_bytes': 0}
        report = b''
        try:
            folder = TaskSpool.open_directory(TASK_ROOT, task_id)
        except OSError:
            folder = None
        if folder is not None:
            try:
                reply['exists'] = True
                reply['markers'] = TaskSpool.markers(folder)
                report = read_regular(folder, 'report.json', TASK_REPORT_LIMIT + 1) or b''
            finally:
                os.close(folder)
        reply['report_bytes'] = len(report)
        return reply, report

    @staticmethod
    def cancel(port, message):
        """Отмена: намерение, Escape не больше одного раза и записанный исход.

        Надгробие — каталог задачи с отметками отмены: запоздавшая доставка того
        же task_id после этого получит task-exists. Escape уходит, только если
        хуки говорят, что сессия занята именно этой задачей, и владелец панели
        подтверждён.

        cancel-intent.json пишется эксклюзивно при первом запросе. Перед каждой
        попыткой Escape cancelled.json получает escape=pending, после — исход.
        Повтор после потерянного ответа Escape не шлёт: отдаёт записанный исход,
        а если исхода нет или он pending (служба упала посреди попытки) —
        outcome=unknown, сверяет оператор. Новая попытка — только после исхода
        refused: Escape тогда точно не уходил (панель в режиме прокрутки, Claude
        ещё не записался в реестр); сколько ждать, решает хост.
        """
        task_id, name, conversation = TaskRequest.fields(message, 'task_id', 'session', 'conversation')
        TaskRequest.check_fresh(message)
        try:
            root = TaskSpool.open_directory(TASK_ROOT)
        except OSError:
            raise TaskRefused('no-spool', 'нет каталога поручений %s' % TASK_ROOT) from None
        try:
            try:
                os.mkdir(task_id, 0o750, dir_fd=root)
                created = True
            except FileExistsError:
                created = False
            folder = os.open(task_id, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC, dir_fd=root)
        finally:
            os.close(root)
        try:
            state = HookStates.read(conversation) or {}
            alive = TaskTmux.alive(name)
            common = {'alive': alive, 'hook': state or None}
            first = TaskSpool.write_marker(folder, 'cancel-intent.json', task_id=task_id, tombstone=created)
            intent = TaskSpool.read_marker(folder, 'cancel-intent.json') or {}
            tombstone = bool(intent.get('tombstone')) if not first else created
            if not first:
                outcome = TaskSpool.read_marker(folder, 'cancelled.json')
                if not outcome or outcome.get('unreadable') or outcome.get('task_id') != task_id \
                        or outcome.get('escape') not in ('sent', 'not-needed', 'refused', 'failed'):
                    return dict(common, repeat=True, outcome='unknown', marked=False, interrupted=False,
                                escape='unknown', tombstone=tombstone)
                if outcome.get('escape') != 'refused':
                    return dict(common, repeat=True, outcome='recorded', marked=False,
                                interrupted=outcome.get('escape') == 'sent', escape=outcome.get('escape'),
                                tombstone=tombstone, escape_problem=outcome.get('escape_problem'),
                                retryable=False)
            escape, escape_problem, retryable = 'not-needed', None, False
            if alive and not tombstone and state.get('task') == task_id \
                    and state.get('state') in ('busy', 'needs_input'):
                # Escape прерывает ход Claude (и отклоняет запрос разрешения); хук
                # Stop после прерывания не приходит, хост считает сессию прерванной.
                TaskSpool.write_file(folder, 'cancelled.json', json.dumps(
                    {'task_id': task_id, 'escape': 'pending', 'at': round(time.time(), 3)}).encode(), exclusive=False)
                problem = None
                try:
                    pane = PaneOwner.bind(name, conversation)
                    problem = PaneOwner.unchanged(pane, name, conversation)
                except TaskRefused as refusal:
                    problem = (refusal.code, refusal.message)
                if problem:
                    escape, escape_problem, retryable = 'refused', problem[1], True
                else:
                    escape = 'sent' if TaskTmux.run('send-keys', '-t', pane['pane_id'], 'Escape') else 'failed'
            TaskSpool.write_file(folder, 'cancelled.json', json.dumps(
                {'task_id': task_id, 'escape': escape, 'tombstone': tombstone, 'escape_problem': escape_problem,
                 'retryable': retryable, 'at': round(time.time(), 3)}).encode(), exclusive=False)
        finally:
            os.close(folder)
        return dict(common, repeat=not first, outcome='recorded', marked=True, interrupted=escape == 'sent',
                    escape=escape, escape_problem=escape_problem, retryable=retryable, tombstone=tombstone)

    @staticmethod
    def sessions(port, message):
        sessions = message.get('sessions')
        if not isinstance(sessions, list) or len(sessions) > 16:
            raise TaskRefused('bad-request', 'sessions — список до 16')
        result = []
        for item in sessions:
            name, conversation = TaskRequest.fields(item if isinstance(item, dict) else {}, 'session', 'conversation')
            result.append({'session': name, 'alive': TaskTmux.alive(name), 'hook': HookStates.read(conversation)})
        return {'sessions': result}

    @staticmethod
    def serve(port, operation, message, label):
        """Одна операция задачи: ответ управлением, отчёт — кадрами данных."""
        data = b''
        port.data_taken = False
        try:
            if not TaskSpool.available():
                raise TaskRefused('tasks-off', 'поручения в этом госте не установлены')
            if operation == 'task-create':
                reply = TaskOperations.create(port, message)
            elif operation == 'task-deliver':
                reply = TaskOperations.deliver(port, message)
            elif operation == 'task-status':
                reply, data = TaskOperations.status(port, message)
            elif operation == 'task-cancel':
                reply = TaskOperations.cancel(port, message)
            else:
                reply = TaskOperations.sessions(port, message)
            reply = dict(reply, ok=True)
        except TaskRefused as refusal:
            reply = dict(refusal.extra, ok=False, error=refusal.code, message=refusal.message,
                         definite=refusal.definite)
            if not port.data_taken:
                TaskRequest.drain_data(port, message)
        except (ValueError, TypeError) as error:
            # Неожиданный ввод не роняет службу: исход неизвестен, решает хост.
            reply = {'ok': False, 'error': 'internal', 'message': type(error).__name__, 'definite': False}
        except OSError as error:
            # Сбой файловой системы посреди операции: исход неизвестен, хост отдаст
            # задачу оператору, а не повторит доставку.
            reply = {'ok': False, 'error': 'io', 'message': 'ошибка ввода-вывода: %s' % error.strerror,
                     'definite': False}
        port.send_report(reply, label, data)


class ChatTerminal:
    """Прямой ввод только в проверенную панель, пока у неё один клиент."""

    def __init__(self, pane: dict[str, str], conversation: str) -> None:
        self.pane = pane
        self.conversation = conversation

    def exclusive(self) -> bool:
        return (len(clients(self.pane['session_id'])) == 1
                and not PaneOwner.unchanged(self.pane, self.pane['session_name'], self.conversation))

    @classmethod
    def connect(cls, name: str, conversation: str, rows: int, cols: int) -> tuple[int, int, 'ChatTerminal']:
        if not isinstance(conversation, str) or not CONVERSATION_ID.fullmatch(conversation):
            raise Refused('нужен идентификатор разговора')
        try:
            pane = PaneOwner.bind(name, conversation)
        except TaskRefused as refusal:
            raise Refused(refusal.message) from None
        if clients(pane['session_id']) or name.startswith('chat-'):
            raise Refused('сессия занята, ввод отключён')
        terminal = cls(pane, conversation)
        child, descriptor = attach_client(name, pane['session_id'], rows, cols)
        if not terminal.exclusive():
            finish(child, descriptor)
            raise Refused('сессия занята или владелец изменился')
        return child, descriptor, terminal


class TurnStorage(Protocol):
    def publish(self, state: str, **fields: str) -> None: ...

    def state(self) -> dict[str, Any]: ...

    def decision(self, ticket: str) -> str: ...

    def decide(self, ticket: str, answer: str) -> None: ...


class TurnFiles(TurnStorage):
    """Каталог одного хода. Запрос и решения неизменяемы, состояние заменяется атомарно."""

    def __init__(self, directory: int) -> None:
        self.directory = directory

    def publish(self, state: str, **fields: str) -> None:
        data = json.dumps(dict(state=state, **fields), ensure_ascii=False).encode()
        if len(data) > TASK_REPORT_LIMIT:
            raise ValueError('слишком большой ответ')
        TaskSpool.write_file(self.directory, 'state.json', data, exclusive=False)

    def state(self) -> dict[str, Any]:
        return json.loads(read_regular(self.directory, 'state.json', TASK_REPORT_LIMIT) or b'{}')

    @staticmethod
    def marker(ticket: str) -> str:
        if ticket != 'cancel' and not NONCE.fullmatch(ticket):
            raise ValueError('неверный запрос решения')
        return ticket + '.json'

    def decision(self, ticket: str) -> str:
        value = TaskSpool.read_marker(self.directory, self.marker(ticket))
        return value.get('answer', '') if value else ''

    def decide(self, ticket: str, answer: str) -> None:
        stored = TaskSpool.write_marker(self.directory, self.marker(ticket), answer=answer)
        if not stored and self.decision(ticket) != answer:
            raise TaskRefused('conflict', 'решение уже принято')


class TurnProgress:
    """Снимок видимого текста для повторного подключения во время ответа."""

    def __init__(self, files: TurnStorage) -> None:
        self.files = files
        self.text = ''
        self.published = 0.0

    def observe(self, event: dict[str, Any]) -> None:
        if event.get('type') != 'stream_event':
            return
        fragment = event.get('event') or {}
        if fragment.get('type') == 'message_start':
            self.text = ''
            self.published = 0.0
        delta = fragment.get('delta') or {}
        if delta.get('type') != 'text_delta' or not isinstance(delta.get('text'), str):
            return
        self.text = (self.text + delta['text'])[-32000:]
        now = time.monotonic()
        if now - self.published >= 0.15:
            self.files.publish('running', text=self.text)
            self.published = now


class ClaudeTurn:
    """Один ход Claude Code с отдельными stdin и stdout. Ввод терминала не используется."""

    def __init__(self, files: TurnStorage, conversation: str) -> None:
        self.files = files
        self.conversation = conversation

    def check_cancel(self) -> None:
        if self.files.decision('cancel'):
            raise InterruptedError

    def permission(self, event: dict[str, Any]) -> dict[str, Any]:
        request = event['request']
        if request.get('subtype') != 'can_use_tool' or not isinstance(request.get('input'), dict):
            raise ValueError('неизвестный запрос')
        ticket = os.urandom(16).hex()
        details = json.dumps({'tool': request['tool_name'], 'input': request['input']}, ensure_ascii=False)
        if len(details.encode()) > 16384:
            raise ValueError('слишком большой запрос разрешения')
        self.files.publish('permission', text=details, ticket=ticket)
        deadline = time.monotonic() + 600
        while not (answer := self.files.decision(ticket)) and time.monotonic() < deadline:
            self.check_cancel()
            time.sleep(0.15)
        self.check_cancel()
        if not answer:
            try:
                self.files.decide(ticket, 'expired')
            except TaskRefused:
                answer = self.files.decision(ticket)
        result = {'behavior': 'deny', 'message': 'Нет разрешения оператора'}
        if answer == 'allow':
            result = {'behavior': 'allow', 'updatedInput': request['input']}
        self.files.publish('running')
        return {'type': 'control_response', 'response': {
            'subtype': 'success', 'request_id': event['request_id'], 'response': result,
        }}

    def exchange(self, child: subprocess.Popen[bytes], prompt: str) -> None:
        assert child.stdin is not None and child.stdout is not None
        greeting = {'type': 'user', 'message': {'role': 'user', 'content': prompt}}
        child.stdin.write(json.dumps(greeting).encode() + b'\n')
        child.stdin.flush()
        buffer = b''
        progress = TurnProgress(self.files)
        while True:
            self.check_cancel()
            if not select.select([child.stdout], [], [], 0.15)[0]:
                continue
            piece = os.read(child.stdout.fileno(), DATA_LIMIT)
            if not piece or len(buffer) > 2 * 1024 * 1024:
                raise ValueError('нет корректного ответа')
            buffer += piece
            while b'\n' in buffer:
                line, buffer = buffer.split(b'\n', 1)
                event = json.loads(line)
                progress.observe(event)
                if event['type'] == 'control_request':
                    child.stdin.write(json.dumps(self.permission(event)).encode() + b'\n')
                    child.stdin.flush()
                if event['type'] == 'result':
                    if event.get('session_id') != self.conversation or event.get('is_error'):
                        raise ValueError('ответ не подтверждён')
                    if event['subtype'] != 'success' or not isinstance(event['result'], str):
                        raise ValueError('нет результата')
                    self.files.publish('done', text=event['result'])
                    return

    def run(self, prompt: str, fresh: bool) -> None:
        args = ['claude', '-p', '--verbose', '--input-format', 'stream-json', '--output-format', 'stream-json',
                '--include-partial-messages', '--permission-prompt-tool', 'stdio', '--permission-mode', 'default',
                '--session-id' if fresh else '--resume', self.conversation]
        self.check_cancel()
        with subprocess.Popen(args, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                              start_new_session=True) as child:
            try:
                self.exchange(child, prompt)
            finally:
                if child.stdin:
                    child.stdin.close()
                if child.poll() is None:
                    try:
                        child.wait(timeout=1)
                    except subprocess.TimeoutExpired:
                        os.killpg(child.pid, signal.SIGTERM)
                        try:
                            child.wait(timeout=2)
                        except subprocess.TimeoutExpired:
                            os.killpg(child.pid, signal.SIGKILL)

    @classmethod
    def main(cls, root: str, turn: str, conversation: str, mode: str) -> None:
        if not NONCE.fullmatch(turn) or not CONVERSATION_ID.fullmatch(conversation):
            raise ValueError('неверный адрес')
        directory = TaskSpool.open_directory(root, 'chat-' + turn)
        files = TurnFiles(directory)
        try:
            prompt = read_regular(directory, 'prompt', ASSIGNMENT_LIMIT)
            if not prompt or not TaskSpool.write_marker(directory, 'started.json'):
                return
            cls(files, conversation).run(prompt.decode(), mode == 'new')
        except InterruptedError:
            files.publish('cancelled')
        except (ValueError, KeyError, TypeError, OSError, AttributeError, RecursionError):
            files.publish('failed', reason='Claude не завершил ход. Проверьте авторизацию и версию в госте.')
        finally:
            os.close(directory)


class ChatHistory:
    """Только текст сообщений выбранного разговора из ограниченного хвоста транскрипта."""

    BLOCK = 512 * 1024
    SCAN_LIMIT = 16 * 1024 * 1024

    @classmethod
    def lines(cls, descriptor: int) -> Iterator[bytes]:
        """Читаем с конца. Части одной строки соединяем до разбора JSON."""
        info = os.fstat(descriptor)
        if not stat.S_ISREG(info.st_mode):
            return
        end = info.st_size
        start = max(0, end - cls.SCAN_LIMIT)
        suffix = b''
        while end > start:
            size = min(cls.BLOCK, end - start)
            end -= size
            block = os.pread(descriptor, size, end)
            if len(block) != size:
                return
            parts = (block + suffix).split(b'\n')
            suffix = parts[0][:cls.BLOCK + 1]
            for line in reversed(parts[1:]):
                if 0 < len(line) <= cls.BLOCK:
                    yield line
        if start == 0 and 0 < len(suffix) <= cls.BLOCK:
            yield suffix

    @staticmethod
    def text(entry: dict[str, Any]) -> str:
        content = entry.get('message', {}).get('content')
        if isinstance(content, str):
            return content
        if not isinstance(content, list):
            return ''
        return '\n'.join(part['text'] for part in content if isinstance(part, dict)
                         and part.get('type') == 'text' and isinstance(part.get('text'), str))

    @staticmethod
    def confirmed_file(folder: str, conversation: str, cwd: str) -> int | None:
        directory = storage('projects', folder)
        if directory is None:
            return None
        try:
            if not record_confirms(directory, conversation, cwd):
                return None
            return os.open(conversation + '.jsonl', os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory)
        finally:
            os.close(directory)

    @classmethod
    def transcript(cls, conversation: str, cwd: str) -> int | None:
        direct = cls.confirmed_file(project_folder(cwd), conversation, cwd)
        if direct is not None or not transcript_confirms(conversation, cwd):
            return direct
        projects = storage('projects')
        if projects is None:
            return None
        try:
            with os.scandir(projects) as folders:
                for folder in folders:
                    if folder.is_dir(follow_symlinks=False):
                        descriptor = cls.confirmed_file(folder.name, conversation, cwd)
                        if descriptor is not None:
                            return descriptor
        finally:
            os.close(projects)
        return None

    @classmethod
    def read(cls, conversation: str, cwd: str) -> list[dict[str, str]]:
        descriptor = cls.transcript(conversation, cwd)
        if descriptor is None:
            return []
        try:
            return cls.messages(cls.lines(descriptor), conversation, cwd)
        finally:
            os.close(descriptor)

    @classmethod
    def messages(cls, lines: Iterator[bytes], conversation: str, cwd: str) -> list[dict[str, str]]:
        messages = []
        budget = 128 * 1024
        for line in lines:
            try:
                entry = json.loads(line)
                if entry.get('sessionId') != conversation or entry.get('cwd') != cwd or entry.get('isMeta'):
                    continue
                if entry.get('type') not in ('user', 'assistant') or entry.get('isSidechain'):
                    continue
                text = cls.text(entry)
            except (ValueError, AttributeError, RecursionError):
                continue
            if text:
                budget -= len(json.dumps(text, ensure_ascii=False).encode())
                if budget < 0:
                    break
                messages.append({'role': entry['type'], 'text': text})
                if len(messages) == 40:
                    break
        return messages[::-1]


class ChatChannel:
    """Запуск адресован паре (разговор, ход). При потере связи доступен тот же результат."""

    def __init__(self, storage_for: Callable[[int], TurnStorage]) -> None:
        self.storage_for = storage_for

    @staticmethod
    def available(conversation: str, cwd: str, fresh: bool) -> str:
        names = tmux_names()
        if names is None:
            return 'Не удалось проверить tmux.'
        if 'chat-' + conversation in names or RESUME_PREFIX + conversation in names:
            return 'У разговора уже есть активный терминал.'
        if fresh:
            if transcript_confirms(conversation, cwd) or registry_place(conversation)[1] is not None:
                return 'Идентификатор уже используется.'
            return ''
        problem = resume_problem(RESUME_PREFIX + conversation, conversation, cwd)
        return problem[0] if problem else ''

    def start(self, message: dict[str, Any], prompt: bytes, cwd: str) -> int:
        turn, conversation = message['turn'], message['conversation']
        mode = message['action']
        try:
            return TaskSpool.open_directory(TASK_ROOT, 'chat-' + turn)
        except FileNotFoundError:
            pass
        TaskSpool.working_directory(cwd)
        reason = self.available(conversation, cwd, mode == 'new')
        if reason:
            raise TaskRefused('unavailable', reason)
        TaskRequest.check_fresh(message)
        directory = TaskSpool.create_folder('chat-' + turn)
        try:
            TaskSpool.write_marker(directory, 'request.json', conversation=conversation, action=mode,
                                   digest=message['assignment_sha256'], cwd=cwd)
            TaskSpool.write_file(directory, 'prompt', prompt)
            files = self.storage_for(directory)
            files.publish('running')
            command = [sys.executable, '-I', os.path.abspath(__file__), '--chat-worker',
                       TASK_ROOT, turn, conversation, mode]
            try:
                create_detached('chat-' + conversation, TASK_ROWS, TASK_COLS, command, cwd)
            except Refused:
                files.publish('failed', reason='Нет подтверждения запуска. Проверьте историю диалога.')
            return directory
        except BaseException:
            os.close(directory)
            raise

    @staticmethod
    def control(files: TurnStorage, state: dict[str, Any], action: str, ticket: str) -> None:
        if action in ('allow', 'deny'):
            if state.get('state') != 'permission' or not ticket or state.get('ticket') != ticket:
                raise TaskRefused('expired', 'разрешение устарело')
            files.decide(ticket, action)
        if action == 'cancel' and state.get('state') in ('running', 'permission'):
            files.decide('cancel', 'stop')

    def handle(self, port: Port, message: dict[str, Any]) -> dict[str, Any]:
        conversation, = TaskRequest.fields(message, 'conversation')
        cwd = message.get('cwd') or TASK_HOME
        if not isinstance(cwd, str) or not TaskRequest.encodable(cwd) or path_problem(cwd):
            raise TaskRefused('bad-cwd', 'неверный каталог')
        action = message.get('action')
        if action == 'history':
            return {'messages': ChatHistory.read(conversation, cwd),
                    'reason': self.available(conversation, cwd, False) or ''}
        turn = message.get('turn')
        if not isinstance(turn, str) or not NONCE.fullmatch(turn):
            raise TaskRefused('bad-turn', 'неверный идентификатор хода')
        if action not in ('status', 'cancel', 'allow', 'deny', 'new', 'resume'):
            raise TaskRefused('bad-action', 'неверная операция чата')
        TaskRequest.check_fresh(message)
        send = action in ('new', 'resume')
        if send:
            prompt = TaskRequest.read_data(port, message.get('assignment_bytes'), message.get('assignment_sha256'))
            directory = self.start(message, prompt, cwd)
        else:
            try:
                directory = TaskSpool.open_directory(TASK_ROOT, 'chat-' + turn)
            except FileNotFoundError:
                return {'state': 'missing'}
        try:
            saved = TaskSpool.read_marker(directory, 'request.json') or {}
            if saved.get('conversation') != conversation or saved.get('cwd') != cwd:
                raise TaskRefused('conflict', 'другой разговор или каталог')
            if send and (saved.get('action') != action or saved.get('digest') != message['assignment_sha256']):
                raise TaskRefused('conflict', 'этот идентификатор уже занят')
            files = self.storage_for(directory)
            state = files.state()
            if state.get('state') in ('running', 'permission') and not TaskTmux.alive('chat-' + conversation):
                state = files.state()
                if state.get('state') in ('running', 'permission'):
                    return {'state': 'failed', 'reason': 'Процесс завершился. Проверьте историю.'}
            self.control(files, state, action, message.get('ticket', ''))
            if state.get('state') == 'permission' and files.decision(state['ticket']):
                return {'state': 'running'}
            return state
        finally:
            os.close(directory)

    def serve(self, port: Port, operation: str, message: dict[str, Any], label: str | None) -> None:
        port.data_taken = False
        data = b''
        try:
            if not TaskSpool.available():
                raise TaskRefused('tasks-off', 'обновите службы гостя')
            result = self.handle(port, message)
            data = json.dumps(result, ensure_ascii=False).encode()
            reply = {'ok': True, 'report_bytes': len(data)}
        except TaskRefused as refusal:
            reply = {'ok': False, 'message': refusal.message, 'error': refusal.code}
        except (OSError, ValueError, TypeError, RecursionError, AttributeError):
            reply = {'ok': False, 'message': 'Не удалось проверить исход операции.', 'definite': False}
        if not port.data_taken:
            TaskRequest.drain_data(port, message)
        port.send_report(reply, label, data)


class ChatIsolation(ChatChannel):
    """Условия выдачи Git. Проверка не меняет ни одного файла в госте."""

    @staticmethod
    def unreadable(error: OSError) -> None:
        raise TaskRefused('unreadable', 'Не удалось проверить рабочие каталоги.') from error

    @classmethod
    def check(cls, conversation: str, initial: bool) -> dict[str, str]:
        if tmux_names() != set():
            raise TaskRefused('occupied', 'ВМ занята или нет подтверждения tmux.')
        projects = os.path.join(CLAUDE_DIR, 'projects')
        if os.path.lexists(projects):
            for _, _, files in os.walk(projects, onerror=cls.unreadable):
                if any(name.endswith('.jsonl') and name != conversation + '.jsonl' for name in files):
                    raise TaskRefused('occupied', 'В ВМ есть другие диалоги. Нужна отдельная ВМ.')
        if initial:
            for _, folders, files in os.walk(TASK_HOME, onerror=cls.unreadable):
                if '.git' in folders or '.git' in files or {'objects', 'refs'} <= set(folders):
                    raise TaskRefused('copies', 'Обнаружена прежняя копия Git. Нужна чистая ВМ.')
        return {'state': 'isolated'}

    def handle(self, port: Port, message: dict[str, Any]) -> dict[str, Any]:
        conversation, = TaskRequest.fields(message, 'conversation')
        TaskRequest.check_fresh(message)
        return self.check(conversation, message.get('action') == 'git-initial')


class HookStateLock:
    """Блокировка .lock каталога состояний: та же, что у task-hook.py.

    Под ней читается прежнее состояние сессии и пишется новое, поэтому хук и
    служба не затирают друг друга.
    """

    def __init__(self):
        self.directory = None
        self.lock = None

    def __enter__(self):
        self.directory = TaskSpool.open_directory(TASK_STATE)
        try:
            self.lock = os.open('.lock', os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_CLOEXEC, 0o660,
                                dir_fd=self.directory)
            fcntl.flock(self.lock, fcntl.LOCK_EX)
        except OSError:
            os.close(self.directory)
            raise
        return self

    def __exit__(self, *problem):
        os.close(self.lock)
        os.close(self.directory)

    def read(self, conversation):
        return TaskSpool.read_marker(self.directory, conversation + '.json') or {}

    def write(self, conversation, entry):
        TaskSpool.write_file(self.directory, conversation + '.json', json.dumps(entry).encode(), exclusive=False)


class SessionClient(NamedTuple):
    child: int
    descriptor: int
    created: bool
    applied: dict[str, bool] | None = None
    terminal: ChatTerminal | None = None


class SessionAction(Protocol):
    @staticmethod
    def connect(name: str, message: dict[str, Any], rows: int, cols: int) -> SessionClient: ...


class OpenSession(SessionAction):
    @staticmethod
    def connect(name: str, message: dict[str, Any], rows: int, cols: int) -> SessionClient:
        if any(key in message for key in ('resume', 'cwd', 'conversation', 'title')):
            raise Refused('open не продолжает разговоры и не задаёт имя: нужны resume или create')
        if not name.startswith(RESUME_PREFIX):
            created = not tmux_check('has-session', '-t', '=' + name)
            return SessionClient(*start_client(name, rows, cols), created)
        target = session_id(name)
        if target is None:
            raise Refused('сессии ' + name + ' нет: разговор продолжают операцией resume')
        if not target:
            raise Refused('не удалось опросить сессии tmux: подключение не выполнено')
        return SessionClient(*attach_client(name, target, rows, cols), False)


class ResumeSession(SessionAction):
    @staticmethod
    def connect(name: str, message: dict[str, Any], rows: int, cols: int) -> SessionClient:
        conversation, cwd = message.get('resume'), message.get('cwd')
        problem, attach = resume_problem(name, conversation, cwd)
        if problem:
            raise Refused(problem)
        if not attach:
            target = create_detached(name, rows, cols, ['claude', '--resume', conversation], cwd)
            return SessionClient(*attach_client(name, target, rows, cols), True)
        target = session_id(name)
        if target is None:
            raise Refused('сессии ' + name + ' уже нет: подключаться не к чему')
        if not target:
            raise Refused('не удалось опросить сессии tmux: подключение не выполнено')
        problem = owner_problem(conversation, name, target)
        if problem:
            raise Refused(problem)
        child, descriptor = attach_client(name, target, rows, cols)
        if owner_problem(conversation, name, target) or session_id(name) != target:
            finish(child, descriptor)
            raise Refused('владелец сессии ' + name + ' сменился во время подключения: подключение отменено')
        return SessionClient(child, descriptor, False)


class CreateSession(SessionAction):
    @staticmethod
    def connect(name: str, message: dict[str, Any], rows: int, cols: int) -> SessionClient:
        fresh_id, title = message.get('conversation'), message.get('title')
        if fresh_id is not None and (not isinstance(fresh_id, str) or not CONVERSATION_ID.match(fresh_id)):
            raise Refused('идентификатор новой сессии не подходит')
        problem = title_problem(title) if title is not None else None
        if problem:
            raise Refused(problem)
        names = tmux_names()
        if names is None:
            raise Refused('не удалось опросить сессии tmux')
        if name in names:
            raise Refused('сессия ' + name + ' уже есть')
        agent, applied = new_agent(fresh_id, title)
        target = create_detached(name, rows, cols, agent)
        return SessionClient(*attach_client(name, target, rows, cols), True, applied)


class OwnedSession(SessionAction):
    @staticmethod
    def connect(name: str, message: dict[str, Any], rows: int, cols: int) -> SessionClient:
        child, descriptor, terminal = ChatTerminal.connect(name, message.get('resume', ''), rows, cols)
        return SessionClient(child, descriptor, False, terminal=terminal)


class SessionService:
    actions: ClassVar[dict[str, type[SessionAction]]] = {
        'open': OpenSession,
        'resume': ResumeSession,
        'create': CreateSession,
        'owned': OwnedSession,
    }

    @staticmethod
    def ping(port: Port, operation: str, message: dict[str, Any], label: str | None) -> None:
        features = ['create', 'resume']
        if TaskSpool.available():
            features.extend(['tasks', 'task-owner', 'chat'])
        port.send(control_frame({'api': API, 'ok': tmux_check('show-options', '-s', 'exit-empty'),
                                 'service': 'session', 'id': label, 'features': features}))

    @classmethod
    def open(cls, port: Port, operation: str, message: dict[str, Any], label: str | None) -> None:
        action = cls.actions.get(operation)
        if action is None:
            port.send(control_frame({'api': API, 'ok': False, 'id': label, 'error': 'операция не поддержана'}))
            return
        cls.attach(port, action, message, label)

    @classmethod
    def attach(
        cls, port: Port, action: type[SessionAction], message: dict[str, Any], label: str | None,
    ) -> None:
        name = message.get('session')
        try:
            if not isinstance(name, str) or not SESSION_NAME.match(name):
                raise Refused('имя сессии не подходит')
            if not tmux_check('show-options', '-s', 'exit-empty'):
                raise Refused('сервер tmux недоступен')
            client = action.connect(name, message, *window(message))
        except Refused as problem:
            port.send(control_frame({'api': API, 'ok': False, 'id': label, 'error': str(problem)}))
            return
        cls.bridge(port, client, name, label)

    @staticmethod
    def bridge(port: Port, client: SessionClient, name: str, label: str | None) -> None:
        reply = {'api': API, 'ok': True, 'id': label, 'session': name, 'created': client.created}
        if client.applied is not None:
            reply['applied'] = client.applied
        try:
            port.send(control_frame(reply))
            try:
                relay(port, client.child, client.descriptor, client.terminal)
            except Replacement:
                raise
            except Gone:
                port.buffer = b''
        finally:
            status = finish(client.child, client.descriptor)
        try:
            port.send(control_frame({'api': API, 'event': 'closed', 'id': label, 'status': status}))
        except Gone:
            pass


SessionHandler = Callable[[Port, str, dict[str, Any], str | None], None]


class SessionRouter:
    def __init__(self, routes: dict[str, SessionHandler], default: SessionHandler) -> None:
        self.routes = routes
        self.default = default

    def dispatch(self, port: Port) -> None:
        while (taken := port.take()) is None:
            port.fill()
        kind, payload = taken
        if kind != FRAME_CONTROL:
            port.send(control_frame({'api': API, 'ok': False, 'error': 'ожидалось управление'}))
            return
        message = parsed(payload)
        if not isinstance(message, dict) or message.get('api') != API:
            port.send(control_frame({'api': API, 'ok': False, 'error': 'версия протокола не та'}))
            return
        operation = message.get('op')
        label = message.get('id') if isinstance(message.get('id'), str) else None
        key = operation if isinstance(operation, str) else ''
        self.routes.get(key, self.default)(port, key, message, label)


class SessionApplication:
    @staticmethod
    def serve(port: Port) -> None:
        routes: dict[str, SessionHandler] = dict.fromkeys(TASK_OPERATIONS, TaskOperations.serve)
        routes['ping'] = SessionService.ping
        routes['chat'] = ChatChannel(TurnFiles).serve
        routes['git-isolation'] = ChatIsolation(TurnFiles).serve
        SessionRouter(routes, SessionService.open).dispatch(port)


serve = SessionApplication.serve


def main():
    try:
        descriptor = os.open(PORT, os.O_RDWR)
    except PermissionError:
        print('нет прав на %s' % PORT, file=sys.stderr)
        return 13
    except FileNotFoundError:
        print('порта %s нет' % PORT, file=sys.stderr)
        return 14
    port = Port(descriptor)
    while True:
        try:
            serve(port)
        except Replacement:
            continue
        except Gone:
            port.buffer = b''
        except OSError as error:
            if error.errno not in (errno.EIO, errno.ENXIO):
                raise
            port.buffer = b''


if __name__ == '__main__':
    if len(sys.argv) == 6 and sys.argv[1] == '--chat-worker':
        ClaudeTurn.main(*sys.argv[2:])
        raise SystemExit(0)
    raise SystemExit(main())
