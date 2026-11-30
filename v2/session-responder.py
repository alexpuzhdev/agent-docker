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


def resume_problem(name, conversation, cwd):
    """Причина отказать в возобновлении или None.

    Возвращает пару (причина, подключиться ли к уже идущей сессии).
    """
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


def relay(port, child, descriptor):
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
                    # Кадр пришёл не целиком. Если он не собирается слишком
                    # долго, поток рассинхронизирован — продолжать нельзя:
                    # байты ушли бы клиенту как попало.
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
                    message = parsed(payload)
                    if not isinstance(message, dict):
                        continue
                    if message.get('op') in ('open', 'create', 'resume', 'ping'):
                        # Это уже другой клиент: прежний хост ушёл, не
                        # попрощавшись. Его сессию отпускаем, а запрос
                        # возвращаем в буфер — ответит на него serve.
                        # Без этого запросы нового клиента обновляли счётчик
                        # keepalive, мёртвая сессия жила вечно, и повторный
                        # вход становился невозможен.
                        port.buffer = frame(FRAME_CONTROL, payload) + port.buffer
                        raise Replacement
                    seen = now
                    if message.get('op') == 'resize':
                        set_size(descriptor, *window(message))
                    elif message.get('op') == 'detach':
                        return
                    continue
                # Признак живого хоста — только кадры его сессии.
                seen = now
                if kind == FRAME_DATA:
                    # Байты терминала идут клиенту tmux, и только ему.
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
            try:
                port.send(frame(FRAME_DATA, data))
            except Gone:
                # Порт не принимает: хост ушёл. Вывод сессии дальше не идёт,
                # но сама сессия и агент в ней продолжают работать.
                raise
        if now - seen > CLIENT_TIMEOUT:
            # Keepalive пропал: уход клиента изнутри гостя иначе не виден.
            raise Gone


def serve(port):
    """Один запрос: ping или открытие сессии с последующим релеем."""
    while True:
        taken = port.take()
        if taken is not None:
            break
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
    # Метка запроса возвращается во всех ответах на него: кадр, оставшийся от
    # прошлого входа, не должен быть принят следующим за ответ ему.
    label = message.get('id') if isinstance(message.get('id'), str) else None
    if operation == 'ping':
        # features — что служба умеет сверх open; у прежней сборки поля нет.
        port.send(control_frame({'api': API, 'ok': tmux_check('show-options', '-s', 'exit-empty'),
                                 'service': 'session', 'id': label,
                                 'features': ['create', 'resume']}))
        return
    if operation not in ('open', 'create', 'resume'):
        port.send(control_frame({'api': API, 'ok': False, 'id': label,
                                 'error': 'операция не поддержана'}))
        return

    def refuse(problem):
        port.send(control_frame({'api': API, 'ok': False, 'id': label, 'error': problem}))

    name = message.get('session')
    if not isinstance(name, str) or not SESSION_NAME.match(name):
        refuse('имя сессии не подходит')
        return
    if not tmux_check('show-options', '-s', 'exit-empty'):
        refuse('сервер tmux недоступен')
        return
    conversation = cwd = None
    agent = None
    reply = {}
    if operation == 'open':
        if any(key in message for key in ('resume', 'cwd', 'conversation', 'title')):
            refuse('open не продолжает разговоры и не задаёт имя: нужны resume или create')
            return
        if name.startswith(RESUME_PREFIX):
            # Имя возобновления зарезервировано: open к нему только
            # подключается, по точному идентификатору и без new-session -A.
            # Иначе исчезновение сессии между проверкой и подключением
            # создало бы под этим именем обычный claude.
            target = session_id(name)
            if target is None:
                refuse('сессии ' + name + ' нет: разговор продолжают операцией resume')
                return
            if not target:
                refuse('не удалось опросить сессии tmux: подключение не выполнено')
                return
            mode = 'attach'
    elif operation == 'resume':
        conversation, cwd = message.get('resume'), message.get('cwd')
        problem, attach = resume_problem(name, conversation, cwd)
        if problem:
            refuse(problem)
            return
        # Подключение — только к сессии, которой владеет этот разговор по
        # реестру; иначе — создание. Режим выбран здесь и дальше не меняется.
        mode = 'attach' if attach else 'create'
        agent = ['claude', '--resume', conversation]
    else:
        fresh_id, title = message.get('conversation'), message.get('title')
        if fresh_id is not None and (not isinstance(fresh_id, str) or
                                     not CONVERSATION_ID.match(fresh_id)):
            refuse('идентификатор новой сессии не подходит')
            return
        if title is not None and title_problem(title):
            refuse(title_problem(title))
            return
        names = tmux_names()
        if names is None:
            refuse('не удалось опросить сессии tmux')
            return
        if name in names:
            # create не подключается к чужой сессии с тем же именем.
            refuse('сессия ' + name + ' уже есть')
            return
        agent, applied = new_agent(fresh_id, title)
        reply['applied'] = applied
        mode = 'create'
    rows, cols = window(message)
    if operation == 'open' and not name.startswith(RESUME_PREFIX):
        created = not tmux_check('has-session', '-t', '=' + name)
        child, descriptor = start_client(name, rows, cols)
    else:
        try:
            if operation == 'open':
                # target зафиксирован выше: подключение только к нему.
                pass
            elif mode == 'create':
                target = create_detached(name, rows, cols, agent, cwd)
            else:
                # Сначала фиксируется точный идентификатор сессии, затем по
                # нему проверяется владелец: так проверка и подключение
                # относятся к одной и той же сессии, даже если имя тем
                # временем пересоздадут.
                target = session_id(name)
                if target is None:
                    raise Refused('сессии ' + name + ' уже нет: подключаться не к чему')
                if not target:
                    raise Refused('не удалось опросить сессии tmux: подключение не выполнено')
                problem = owner_problem(conversation, name, target)
                if problem:
                    raise Refused(problem)
            child, descriptor = attach_client(name, target, rows, cols)
        except Refused as problem:
            refuse(str(problem))
            return
        if operation == 'resume' and mode == 'attach':
            # Повторная сверка уже после подключения: если за это время
            # владелец ушёл из этой сессии или имя заняла другая, клиент
            # отключается, и хосту уходит отказ, а не ok.
            if owner_problem(conversation, name, target) or session_id(name) != target:
                finish(child, descriptor)
                refuse('владелец сессии ' + name + ' сменился во время подключения: '
                       'подключение отменено')
                return
        created = mode == 'create'
    try:
        port.send(control_frame(dict({'api': API, 'ok': True, 'id': label,
                                      'session': name, 'created': created}, **reply)))
        try:
            relay(port, child, descriptor)
        except Replacement:
            raise
        except Gone:
            port.buffer = b''
    finally:
        status = finish(child, descriptor)
    try:
        port.send(control_frame({'api': API, 'event': 'closed', 'id': label, 'status': status}))
    except Gone:
        # Хоста уже нет: сообщать некому, и это не мешает принять следующий
        # запрос — сессия и агент в ней остались живы.
        pass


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
    raise SystemExit(main())
