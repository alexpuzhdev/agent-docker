"""Гостевая служба канала сессий: отвечает списком живых сессий tmux.

Служба принимает hello, sessions и history с необязательной отметкой cursor,
выполняет только читающие команды tmux с фиксированным списком аргументов и
никогда не запускает оболочку. Ни send-keys, ни kill-session, ни attach здесь
нет: канал существует, чтобы смотреть, а не управлять, и работающий агент не
должен замечать опрос.

Устройство канала — /dev/virtio-ports/atrice.control. Сети служба не
открывает и портов не слушает; запускается от обычного пользователя, под тем
же UID, что и агенты, иначе не увидит их сервер tmux.

Сокет tmux один и общий: /run/atrice/sessions/atrice. Каталог сокета создаётся
заранее, systemd-tmpfiles, и ни агент, ни служба его не создают — служба при
ProtectSystem=strict и не может. Поэтому ответ не зависит от того, запускался
ли tmux в этом госте хоть раз: отсутствие сокета определяется stat по точному
пути, без вызова tmux, и означает пустой список, а отказ доступа к сокету
остаётся отказом.

Про модель потока. Порт virtio — двунаправленное непозиционируемое
устройство, и open(port, 'r+') для него не годится: текстовый режим r+ строит
BufferedRandom, которому нужен seek, и на непозиционируемом устройстве это
даёт io.UnsupportedOperation. Поэтому порт открывается одним файловым
дескриптором через os.open и читается os.read без буферизации: чтение идёт до
перевода строки, запись — целиком одним вызовом.

Коды выхода: 13 — нет прав на порт, 14 — порта нет. Служба в этих случаях
завершается, а перезапуск оставлен systemd: причина видна в journalctl.
"""

import heapq
import json
import os
import re
import stat
import subprocess
import sys

PORT = os.environ.get('AGENT_DOCKER_CONTROL_PORT', '/dev/virtio-ports/atrice.control')
# Сокет tmux задаётся полным путём, а не меткой -L. Метка заставляет tmux
# самому создать каталог сокета (<TMUX_TMPDIR>/tmux-<uid>), и на чистой Debian
# KVM первый запрос до любого запуска tmux падал именно на этом: у службы
# ProtectSystem=strict, вся иерархия только для чтения, mkdir отвечает EROFS,
# и отказ выглядел как tmux-failed. Обычный вызов tmux в консоли готовил
# каталог, после чего тот же запрос отвечал пустым списком — то есть ответ
# зависел от первого запуска tmux. Каталог теперь создаётся заранее
# (/usr/lib/tmpfiles.d/atrice-sessions.conf) и общий для агентов и службы, а с
# -S tmux каталогов не создаёт вовсе: сюда он только подключается.
SOCKET_PATH = os.environ.get('AGENT_DOCKER_TMUX_SOCKET_PATH',
                             '/run/atrice/sessions/atrice')
# Прежний путь сокета по метке atrice в /tmp. Он проверяется вторым и только
# на существование: гость или стенд, где сессия уже запущена прежним способом,
# не должен остаться без списка. Пустое значение отключает поиск.
LEGACY_SOCKET_PATH = os.environ.get('AGENT_DOCKER_TMUX_SOCKET_LEGACY',
                                    '/tmp/tmux-%d/atrice' % os.getuid())
REQUEST_LIMIT = 4096
API = 1
# Разделитель печатный намеренно. Управляющий байт здесь не годится: tmux 3.5a
# экранирует непечатные символы в выводе -F, и ASCII US превращался в четыре
# буквальных байта \037. Разбор не находил разделителя, отбрасывал все строки
# и отдавал пустой список — живые сессии выглядели как их отсутствие.
SEPARATOR = '|@|'
# Свободное поле идёт последним и отделяется с ограничением числа частей:
# пробелы и неожиданные символы в имени команды тогда не ломают остальные поля.
LIST_FORMAT = SEPARATOR.join(['#{session_name}', '#{session_created}',
                              '#{session_attached}', '#{pane_current_command}'])
# Признаки в stderr tmux. Порядок важен: отказ доступа проверяется первым,
# иначе "error connecting to ... (Permission denied)" попал бы в отсутствие
# сервера и отказ превратился бы в пустой список.
DENIED = ('permission denied',)
# Сервера ещё нет: до первого запуска сокета просто не существует. tmux 3.5a
# в этом случае пишет "error connecting to <путь> (No such file or directory)",
# а запущенный ранее и закрытый сервер даёт "no server running on <путь>".
ABSENT = ('no server running', 'no such file or directory')


class Channel:
    """Двунаправленный непозиционируемый поток поверх одного дескриптора."""

    def __init__(self, descriptor):
        self.descriptor = descriptor

    def read_line(self, limit=REQUEST_LIMIT):
        """Читает запрос до перевода строки, не выходя за предел размера."""
        collected = bytearray()
        while b'\n' not in collected:
            if len(collected) >= limit:
                return bytes(collected[:limit])
            piece = os.read(self.descriptor, 1)
            if not piece:
                break
            collected += piece
        return bytes(collected)

    def write_line(self, data):
        """Пишет ответ целиком: короткие записи дописываются."""
        payload = data if data.endswith(b'\n') else data + b'\n'
        sent = 0
        while sent < len(payload):
            sent += os.write(self.descriptor, payload[sent:])


def tmux_environment():
    """Окружение для tmux: C-локаль, чтобы stderr разбирался предсказуемо.

    Строку ошибки даёт strerror, и в другой локали она переводится. Разбор по
    переведённому тексту не срабатывал, и отсутствие сервера выглядело как
    неизвестный отказ.
    """
    environment = dict(os.environ)
    environment['LC_ALL'] = 'C'
    environment['LANG'] = 'C'
    return environment


def tmux(socket_path, *arguments):
    """Выполняет читающую команду tmux без оболочки на названном сокете."""
    return subprocess.run(['tmux', '-S', socket_path, *arguments],
                          capture_output=True, text=True, timeout=5,
                          env=tmux_environment())


def socket_candidates():
    """Пути сокета по порядку: выделенный каталог, затем прежний в /tmp."""
    paths = [SOCKET_PATH]
    if LEGACY_SOCKET_PATH and LEGACY_SOCKET_PATH != SOCKET_PATH:
        paths.append(LEGACY_SOCKET_PATH)
    return paths


def socket_state():
    """Ищет сокет сервера tmux, не запуская tmux.

    Возвращает пару (состояние, путь): 'present' — сокет на месте, 'absent' —
    точного сокета нет ни по одному пути, 'denied' — путь есть, но доступ к
    нему закрыт, 'unknown' — по пути лежит не сокет или stat отказал иначе.

    Проверка именно точного пути и именно через stat: отсутствие сокета — это
    отсутствие сессий, а отказ доступа маскировать пустым списком нельзя, и
    различить их по тексту stderr tmux нельзя тем более, потому что до него
    дело не доходит — tmux с меткой падает раньше, на создании каталога.
    """
    denied = None
    strange = None
    for path in socket_candidates():
        try:
            found = os.stat(path)
        except (FileNotFoundError, NotADirectoryError):
            continue
        except PermissionError:
            # Отказ доступа запоминается и не превращается в пустой список:
            # сессии могут быть живы, просто служба их не видит.
            denied = denied or path
            continue
        except OSError:
            strange = strange or path
            continue
        if stat.S_ISSOCK(found.st_mode):
            return 'present', path
        # По пути сокета лежит обычный файл или каталог: это не сервер tmux и
        # не его отсутствие, а неисправная настройка, и молчать о ней нельзя.
        strange = strange or path
    if denied is not None:
        return 'denied', denied
    if strange is not None:
        return 'unknown', strange
    return 'absent', None


def classify_failure(stderr):
    """Различает отказ доступа, отсутствие сервера и прочие отказы tmux."""
    problem = stderr.lower()
    if any(mark in problem for mark in DENIED):
        return 'denied'
    if any(mark in problem for mark in ABSENT):
        return 'absent'
    return 'unknown'


def version():
    try:
        result = subprocess.run(['tmux', '-V'], capture_output=True, text=True,
                                timeout=5, env=tmux_environment())
    except (OSError, subprocess.SubprocessError):
        return None
    if result.returncode != 0:
        return None
    return result.stdout.strip().removeprefix('tmux ') or None


def sessions():
    """Список живых сессий.

    Возвращает пару (список записей, число пропущенных строк), 'denied' при
    отказе доступа к серверу tmux и 'unparsed', если tmux что-то напечатал, но
    ни одна строка не разобралась. Последнее важно отличать от пустого списка:
    именно так молча терялись живые сессии, когда формат вывода не совпал.

    Подтверждённое отсутствие сервера — это успех с пустым списком, а не
    отказ: до первого запуска агента сессий просто нет. Этот случай решается
    до вызова tmux, по точному пути сокета, поэтому ответ не зависит от того,
    запускал ли кто-нибудь tmux в этом госте раньше.
    """
    state, path = socket_state()
    if state == 'denied':
        return 'denied'
    if state == 'unknown':
        return None
    if state == 'absent':
        # Сокета нет: сервера нет, сессий нет. tmux не вызывается вовсе.
        return [], 0
    try:
        result = tmux(path, 'list-sessions', '-F', LIST_FORMAT)
    except (OSError, subprocess.SubprocessError):
        return None
    if result.returncode != 0:
        failure = classify_failure(result.stderr)
        # Служба работает не под тем UID и чужой сокет ей недоступен.
        if failure == 'denied':
            return 'denied'
        # Сервера нет — это не ошибка, а пустой список. Пара возвращается и
        # здесь: распаковка в answer одинакова для всех успешных ответов.
        if failure == 'absent':
            return [], 0
        return None
    found = []
    skipped = 0
    for line in result.stdout.splitlines():
        fields = line.split(SEPARATOR, 3)
        if len(fields) != 4:
            skipped += 1
            continue
        try:
            created = int(fields[1])
        except ValueError:
            skipped += 1
            continue
        found.append({'name': fields[0], 'created': created,
                      'attached': fields[2] == '1', 'command': fields[3]})
    if skipped and not found:
        return 'unparsed'
    return found, skipped


# История разговоров Claude Code в этом госте. Источник — файлы самого
# Claude Code в домашнем каталоге агента, служба их только читает
# (ProtectHome=read-only). На хост уходит минимум: точный идентификатор,
# рабочий каталог, время последней записи, статус и имя, заданное
# пользователем (--name или /rename). Текст переписки, заголовки, которые
# модель придумала по содержимому, и любые другие поля записей не покидают
# гостя.
CLAUDE_DIR = os.environ.get('AGENT_DOCKER_CLAUDE_DIR',
                            os.path.join(os.path.expanduser('~'), '.claude'))
PROC_DIR = os.environ.get('AGENT_DOCKER_PROC_DIR', '/proc')
CONVERSATION_ID = re.compile(
    r'^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$')
TMUX_SESSION = re.compile(r'^[A-Za-z0-9][A-Za-z0-9-]{0,63}$')
HISTORY_LIMIT = 50
# Рабочий каталог ищется в начале транскрипта. Предел пути общий для
# истории, хоста и кадра управления прямого входа.
HEAD_LIMIT = 64 * 1024
RECORD_LIMIT = 64 * 1024
PATH_LIMIT = 1024
NAME_LIMIT = 64
TITLE_MARK = b'"custom-title"'
# Имя пользователя может стоять задолго до конца длинного транскрипта,
# поэтому файл просматривается целиком, но один раз: служба помнит, до
# какого места дочитала каждый файл, и дальше читает только дописанное. За
# один запрос просматривается не больше SCAN_BUDGET; не уместившийся файл
# пока смотрится по хвосту, а дочитывается следующими запросами.
SCAN_BUDGET = 64 * 1024 * 1024
SCAN_CHUNK = 1024 * 1024
TAIL_LIMIT = 1024 * 1024
TITLE_CACHE = {}
CACHE_LIMIT = 4096
# Ответ обязан поместиться в предел читателя (65536 байт): записи сверх
# бюджета не отбрасываются молча, а считаются в поле truncated.
REPLY_BUDGET = 48 * 1024
CONTROL_BYTES = re.compile(r'[\x00-\x1f\x7f]')
OPEN_FILE = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC
OPEN_DIR = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC


class Missing(Exception):
    """Каталога хранилища нет: это не отказ, а пустая история."""


def storage(*parts):
    """Дескриптор каталога хранилища Claude без перехода по ссылкам.

    Корень (~/.claude) открывается как есть, каждая часть ниже — с O_NOFOLLOW
    относительно предыдущей: подменённый ссылкой каталог не уводит чтение за
    пределы хранилища. Отсутствие — Missing, прочий отказ — OSError.
    """
    try:
        descriptor = os.open(CLAUDE_DIR, os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC)
    except FileNotFoundError as error:
        raise Missing from error
    for part in parts:
        try:
            child = os.open(part, OPEN_DIR, dir_fd=descriptor)
        except FileNotFoundError as error:
            raise Missing from error
        finally:
            os.close(descriptor)
        descriptor = child
    return descriptor


def open_regular(directory, name):
    """Дескриптор и stat обычного файла или None.

    O_NONBLOCK не даёт зависнуть на FIFO, O_NOFOLLOW — уйти по ссылке, а
    fstat отсекает всё, что не обычный файл.
    """
    try:
        descriptor = os.open(name, OPEN_FILE, dir_fd=directory)
    except OSError:
        return None
    try:
        found = os.fstat(descriptor)
    except OSError:
        os.close(descriptor)
        return None
    if not stat.S_ISREG(found.st_mode):
        os.close(descriptor)
        return None
    return descriptor, found


def read_at(descriptor, offset, limit):
    try:
        return os.pread(descriptor, limit, offset)
    except OSError:
        return b''


def process_alive(pid, started):
    """Жив ли процесс pid, запущенный в момент started (поле 22 stat).

    Сверка времени запуска отсекает переиспользованный номер: запись реестра
    умершего агента иначе выглядела бы живой из-за чужого процесса.
    """
    try:
        descriptor = os.open(os.path.join(PROC_DIR, str(pid), 'stat'), OPEN_FILE)
    except OSError:
        return False
    try:
        fields = os.read(descriptor, 4096).rsplit(b')', 1)[1].split()
    except (OSError, IndexError):
        return False
    finally:
        os.close(descriptor)
    return len(fields) > 19 and fields[19].decode('ascii', 'replace') == str(started)


def running_conversations():
    """Живые разговоры по реестру Claude Code: идентификатор → сессия tmux.

    Реестр — ~/.claude/sessions/<pid>.json, его ведёт сам Claude Code. Пустая
    строка вместо имени означает, что разговор идёт вне tmux Atrice. None —
    реестра нет или он не обычный каталог (прежняя версия Claude Code,
    ссылка): живость тогда неизвестна, и выдавать её за «завершён» нельзя.
    """
    try:
        directory = storage('sessions')
    except (Missing, OSError):
        return None
    running = {}
    try:
        names = [entry.name for entry in os.scandir(directory)
                 if entry.name.endswith('.json') and entry.is_file(follow_symlinks=False)]
        for name in names:
            opened = open_regular(directory, name)
            if opened is None:
                continue
            descriptor, _ = opened
            try:
                content = read_at(descriptor, 0, RECORD_LIMIT)
            finally:
                os.close(descriptor)
            try:
                record = json.loads(content)
            except ValueError:
                continue
            if not isinstance(record, dict):
                continue
            conversation = record.get('sessionId')
            pid = record.get('pid')
            if not isinstance(conversation, str) or not CONVERSATION_ID.match(conversation):
                continue
            if not isinstance(pid, int) or isinstance(pid, bool) or pid <= 0:
                continue
            if not process_alive(pid, record.get('procStart')):
                continue
            place = record.get('tmux')
            session = place.split(':', 1)[0] if isinstance(place, str) else ''
            running[conversation] = session if TMUX_SESSION.match(session) else ''
    except OSError:
        return None
    finally:
        os.close(directory)
    return running


def transcript_cwd(descriptor, conversation):
    """Рабочий каталог из первой записи с точно этим sessionId."""
    for line in read_at(descriptor, 0, HEAD_LIMIT).split(b'\n'):
        if b'"cwd"' not in line:
            continue
        try:
            record = json.loads(line)
        except ValueError:
            continue
        if not isinstance(record, dict) or record.get('sessionId') != conversation:
            continue
        cwd = record.get('cwd')
        if isinstance(cwd, str) and cwd.startswith('/'):
            return cwd
        return None
    return None


def scan_titles(descriptor, start, end, conversation, title):
    """Последнее имя custom-title между start и end и позиция конца строк."""
    offset = start
    carry = b''
    while offset < end:
        chunk = read_at(descriptor, offset, min(SCAN_CHUNK, end - offset))
        if not chunk:
            break
        offset += len(chunk)
        lines = (carry + chunk).split(b'\n')
        carry = lines.pop()
        for line in lines:
            if TITLE_MARK not in line:
                continue
            try:
                record = json.loads(line)
            except ValueError:
                continue
            if isinstance(record, dict) and record.get('type') == 'custom-title' and \
                    record.get('sessionId') == conversation and isinstance(record.get('customTitle'), str):
                title = CONTROL_BYTES.sub(' ', record['customTitle']).strip()[:NAME_LIMIT]
    return offset - len(carry), title


def transcript_name(descriptor, found, conversation, budget):
    """Имя, заданное пользователем, с продолжением просмотра между запросами.

    Каждый запрос продвигает сохранённую позицию не больше чем на остаток
    бюджета, поэтому файл больше SCAN_BUDGET дочитывается за несколько
    запросов. Пока он не дочитан, имя из хвоста главнее найденного раньше:
    оно записано позже.
    """
    key = (found.st_dev, found.st_ino)
    start, title = 0, ''
    cached = TITLE_CACHE.get(key)
    if cached is not None and cached[0] <= found.st_size:
        start, title = cached
    step = min(found.st_size - start, budget[0])
    if step > 0:
        budget[0] -= step
        position, title = scan_titles(descriptor, start, start + step, conversation, title)
        if position <= start:
            # Строка длиннее бюджета: имени в ней быть не может, она пропускается.
            position = start + step
        if len(TITLE_CACHE) > CACHE_LIMIT:
            TITLE_CACHE.clear()
        TITLE_CACHE[key] = (position, title)
        start = position
    if start >= found.st_size:
        return title
    tail = max(found.st_size - TAIL_LIMIT, start)
    _, recent = scan_titles(descriptor, tail, found.st_size, conversation, '')
    return recent or title


class HistoryPage:
    """Ограниченная выборка строго старше отметки предыдущей страницы."""

    def __init__(self, cursor: str) -> None:
        self.cursor = cursor
        self.rows: list[tuple[int, str, str]] = []
        self.remaining = 0

    def offer(self, updated: int, conversation: str, folder: str) -> None:
        if updated < 0 or (self.cursor and f'{updated:019d}:{conversation}' >= self.cursor):
            return
        heapq.heappush(self.rows, (updated, conversation, folder))
        if len(self.rows) > HISTORY_LIMIT:
            heapq.heappop(self.rows)
            self.remaining += 1

    @classmethod
    def reply(cls, request: dict[str, object]) -> dict[str, object]:
        cursor = request.get('cursor', '')
        if not isinstance(cursor, str) or (cursor and not (
            re.fullmatch(r'[0-9]{19}:', cursor[:20]) and CONVERSATION_ID.fullmatch(cursor[20:])
        )):
            return {'ok': False, 'api': API, 'error': 'bad-cursor'}
        page = cls(cursor)
        result = page.history()
        if result is None:
            return {'ok': False, 'api': API, 'error': 'history-unreadable'}
        listed, skipped, known, truncated = result
        reply: dict[str, object] = {
            'ok': True, 'api': API, 'history': listed, 'skipped': skipped, 'liveKnown': known, 'cursor': cursor,
        }
        if truncated:
            updated, conversation, _ = page.rows[len(listed) + skipped - 1]
            reply.update(truncated=truncated, nextCursor=f'{updated:019d}:{conversation}')
        return reply

    def history(self) -> tuple[list[dict[str, object]], int, bool, int] | None:
        """Метаданные разговоров из обычных файлов без перехода по ссылкам."""
        try:
            projects = storage('projects')
        except Missing:
            return [], 0, running_conversations() is not None, 0
        except OSError:
            return None
        try:
            folders = (entry.name for entry in os.scandir(projects) if entry.is_dir(follow_symlinks=False))
            for folder in folders:
                try:
                    base = os.open(folder, OPEN_DIR, dir_fd=projects)
                except OSError:
                    continue
                try:
                    for entry in os.scandir(base):
                        conversation = entry.name[:-6] if entry.name.endswith('.jsonl') else ''
                        if not CONVERSATION_ID.fullmatch(conversation) or \
                                not entry.is_file(follow_symlinks=False):
                            continue
                        updated = int(entry.stat(follow_symlinks=False).st_mtime)
                        self.offer(updated, conversation, folder)
                except OSError:
                    pass
                finally:
                    os.close(base)
        except OSError:
            os.close(projects)
            return None
        self.rows.sort(reverse=True)
        running = running_conversations()
        listed: list[dict[str, object]] = []
        skipped = 0
        truncated = self.remaining
        size = 384
        budget = [SCAN_BUDGET]
        try:
            for updated, conversation, folder in self.rows:
                if size > REPLY_BUDGET:
                    truncated += 1
                    continue
                try:
                    base = os.open(folder, OPEN_DIR, dir_fd=projects)
                except OSError:
                    skipped += 1
                    continue
                try:
                    opened = open_regular(base, conversation + '.jsonl')
                finally:
                    os.close(base)
                if opened is None:
                    skipped += 1
                    continue
                descriptor, stat_result = opened
                try:
                    cwd = transcript_cwd(descriptor, conversation)
                    name = transcript_name(descriptor, stat_result, conversation, budget) if cwd else ''
                finally:
                    os.close(descriptor)
                if cwd is None or len(cwd.encode('utf-8', 'surrogatepass')) > PATH_LIMIT or \
                        CONTROL_BYTES.search(cwd):
                    skipped += 1
                    continue
                entry = {'id': conversation, 'cwd': cwd, 'updated': updated, 'name': name}
                if running is not None and conversation in running:
                    entry['status'] = 'live'
                    entry['session'] = running[conversation]
                elif running is not None:
                    entry['status'] = 'finished'
                else:
                    entry['status'] = 'unknown'
                cost = len(json.dumps(entry, ensure_ascii=False).encode()) + 2
                if size + cost > REPLY_BUDGET:
                    truncated += 1
                    size = REPLY_BUDGET + 1
                    continue
                size += cost
                listed.append(entry)
        finally:
            os.close(projects)
        return listed, skipped, running is not None, truncated


def answer(request):
    operation = request.get('op') if isinstance(request, dict) else None
    if operation == 'history':
        return HistoryPage.reply(request)
    installed = version()
    if installed is None:
        return {'ok': False, 'api': API, 'error': 'no-tmux'}
    if operation == 'hello':
        # socket — добавка в рамках api 1: состояние сокета видно до запроса
        # списка, и диагностика на хосте различает «сессий нет» и «служба не
        # видит сокет». Читатель, который поля не знает, его не заметит.
        return {'ok': True, 'api': API, 'tmux': installed,
                'socket': socket_state()[0]}
    if operation != 'sessions':
        return {'ok': False, 'api': API, 'error': 'unknown-op'}
    found = sessions()
    if found == 'denied':
        return {'ok': False, 'api': API, 'error': 'no-permission'}
    if found == 'unparsed':
        return {'ok': False, 'api': API, 'error': 'format-unparsed'}
    if found is None:
        return {'ok': False, 'api': API, 'error': 'tmux-failed'}
    listed, skipped = found
    # skipped — необязательное поле в рамках api 1: читатель, который его не
    # знает, просто его не заметит, а знающий покажет, что часть строк
    # tmux разобрать не удалось.
    return {'ok': True, 'api': API, 'sessions': listed, 'skipped': skipped}


def serve(channel):
    """Обслуживает один запрос: строка на вход, строка на выход."""
    line = channel.read_line()
    if not line.strip():
        return False
    try:
        request = json.loads(line)
    except (json.JSONDecodeError, UnicodeDecodeError):
        request = None
    channel.write_line(json.dumps(answer(request), ensure_ascii=False).encode())
    return True


def main():
    try:
        descriptor = os.open(PORT, os.O_RDWR | os.O_NOCTTY)
    except PermissionError:
        print('Нет прав на %s: служба должна работать под UID владельца порта.' % PORT,
              file=sys.stderr)
        raise SystemExit(13)
    except FileNotFoundError:
        print('Порт %s не найден: гость запущен без канала сессий.' % PORT, file=sys.stderr)
        raise SystemExit(14)
    try:
        while True:
            serve(Channel(descriptor))
    finally:
        os.close(descriptor)


if __name__ == '__main__':
    main()
