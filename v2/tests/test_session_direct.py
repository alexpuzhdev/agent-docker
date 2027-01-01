"""Прямой вход в управляемую сессию: сквозная проверка обеих половин.

Стенд повторяет настоящую связку целиком, кроме tmux и QEMU. Запускаются
настоящие v2/session-responder.py (гостевая сторона) и v2/session.py (сторона
контейнера); между ними — мост, который делает то же, что порт virtio: копирует
байты между сокетом хоста и устройством гостя. Устройством служит pty в
неформатированном режиме, сокетом — обычный AF_UNIX, как у QEMU.

tmux подставной, но ведёт себя как настоящий в том, что здесь проверяется:
new-session -A подключается к существующей сессии и создаёт отсутствующую,
клиент живёт отдельно от сессии, SIGHUP отсоединяет клиента, сессия и её
процесс остаются жить, а SIGWINCH клиент видит и записывает новый размер.
Serial-консоли в стенде нет вовсе: её сокет создаётся пустым, и проверяется,
что в него не пришло ни байта.
"""
import importlib.util
import json
import re
import os
import pty
import select
import shlex
import shutil
import signal
import socket
import struct
import subprocess
import sys
import tempfile
import termios
import threading
import time
import tty
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

ROOT = Path(__file__).resolve().parents[2]
RESPONDER = ROOT / 'v2' / 'session-responder.py'
# Служба прямого входа сборки 0.1.0 как есть: так проверяется, что новый
# хост не принимает её молчаливое согласие за поддержку новых операций.
RESPONDER_010 = ROOT / 'v2' / 'tests' / 'fixtures' / 'session-responder-0.1.0.py'
HOST = ROOT / 'v2' / 'session.py'
FRAME_DATA = 1
FRAME_CONTROL = 2

FAKE_TMUX = '''#!/usr/bin/env python3
"""Подставной tmux: ровно то поведение, на которое опирается служба.

Клиент переводит свой терминал в неформатированный режим, как настоящий: без
этого канонический режим придерживал бы ввод до перевода строки и добавлял эхо
ядра, и проверка зависела бы от момента. Pid агента записывает родитель, а не
сам агент: иначе файл появлялся бы позже, чем сессия в реестре.
"""
import os, signal, sys, time, tty
from pathlib import Path

work = Path(os.environ['FAKE_TMUX_STATE'])
registry = work / 'sessions'
(work / 'argv.log').open('a').write(' '.join(sys.argv[1:]) + '\\n')
names = registry.read_text().split() if registry.exists() else []

def known(name):
    return name in names

# Точные идентификаторы сессий, как у настоящего tmux: «$» и номер, который
# не переиспользуется. Строка файла ids — «$N имя», последняя для имени — её.
ids_file = work / 'ids'

def id_of(name):
    found = None
    for row in (ids_file.read_text().splitlines() if ids_file.exists() else []):
        identifier, _, owner = row.partition(' ')
        if owner == name:
            found = identifier
    return found if known(name) else None

def remember(name):
    counter = work / 'next-id'
    number = int(counter.read_text()) if counter.exists() else 0
    counter.write_text(str(number + 1))
    ids_file.open('a').write('$%d %s\\n' % (number, name))
    return '$%d' % number

def resolve(target):
    """Имя живой сессии по цели «=имя» или «$N»; None — такой нет."""
    if target.startswith('$'):
        return next((name for name in names if id_of(name) == target), None)
    target = target[1:] if target.startswith('=') else target
    return target if known(target) else None

def spawn_agent(name):
    # Сессия с живущим в ней агентом: он переживает уход клиента. Как у
    # настоящего сервера tmux, у агента нет каналов вызвавшего процесса.
    agent = os.fork()
    if agent == 0:
        os.setsid()
        devnull = os.open(os.devnull, os.O_RDWR)
        for descriptor in (0, 1, 2):
            os.dup2(devnull, descriptor)
        signal.signal(signal.SIGHUP, signal.SIG_IGN)
        while True:
            time.sleep(3600)
    (work / ('agent-%s.pid' % name)).write_text(str(agent))
    names.append(name)
    registry.write_text('\\n'.join(names) + '\\n')
    return remember(name)

if 'show-options' in sys.argv:
    raise SystemExit(0 if (work / 'server').exists() else 1)

if 'list-sessions' in sys.argv:
    # Опрос имён сессий; файл list-fails изображает сбой сервера tmux.
    if (work / 'list-fails').exists():
        sys.stderr.write('server exited unexpectedly\\n')
        raise SystemExit(1)
    # Формат как у настоящего: с #{session_id} — «$N имя», иначе только имя.
    with_id = '#{session_id} #{session_name}' in sys.argv
    rename = work / 'rename-before-id'
    if with_id and rename.exists():
        # Гонка подмены: прежнюю сессию увели из-под имени — её процесс жив,
        # и запись реестра о нём по-прежнему называет это имя, — а под тем же
        # именем тут же создали другую сессию с другим агентом.
        moved = rename.read_text().strip()
        rename.unlink()
        names.remove(moved)
        registry.write_text(''.join(item + '\\n' for item in names))
        spawn_agent(moved)
    sys.stdout.write(''.join(('%s %s' % (id_of(name), name) if with_id else name) + '\\n'
                             for name in names))
    raise SystemExit(0)

if 'has-session' in sys.argv:
    raise SystemExit(0 if resolve(sys.argv[-1]) else 1)

if 'list-panes' in sys.argv:
    # pid процесса единственной панели сессии — её агента.
    name = resolve(sys.argv[sys.argv.index('-t') + 1])
    if not name:
        sys.stderr.write("can't find session\\n")
        raise SystemExit(1)
    sys.stdout.write((work / ('agent-%s.pid' % name)).read_text().strip() + '\\n')
    raise SystemExit(0)

if 'list-clients' in sys.argv:
    target = resolve(sys.argv[sys.argv.index('-t') + 1])
    clients = work / 'clients'
    for row in (clients.read_text().splitlines() if clients.exists() else []):
        owner, _, tty_name = row.partition(' ')
        if owner == target:
            sys.stdout.write(tty_name + '\\n')
    raise SystemExit(0)

if 'new-session' in sys.argv and '-d' in sys.argv:
    # Атомарное создание без подключения. Файл occupy-before-create
    # изображает гонку: имя заняли между проверкой службы и созданием.
    name = sys.argv[sys.argv.index('-s') + 1]
    if (work / 'occupy-before-create').exists() and not known(name):
        spawn_agent(name)
    if known(name):
        sys.stderr.write('duplicate session: %s\\n' % name)
        raise SystemExit(1)
    identifier = spawn_agent(name)
    if '-P' in sys.argv:
        sys.stdout.write(identifier + '\\n')
    raise SystemExit(0)

attaching = 'attach-session' in sys.argv
if not attaching and 'new-session' not in sys.argv:
    raise SystemExit('подставной tmux такого не умеет: %s' % sys.argv[1:])

if attaching:
    # Подключение без создания. Файл vanish-before-attach изображает
    # обратную гонку: подтверждённая сессия исчезла перед подключением.
    target = sys.argv[sys.argv.index('-t') + 1]
    name = resolve(target)
    if (work / 'vanish-before-attach').exists() and name:
        names.remove(name)
        registry.write_text(''.join(item + '\\n' for item in names))
    if (work / 'replace-before-attach').exists() and name:
        # Имя освободили и тут же заняли заново: у новой сессии другой
        # идентификатор, и вход по прежнему не должен в неё попасть.
        os.kill(int((work / ('agent-%s.pid' % name)).read_text()), signal.SIGKILL)
        names.remove(name)
        spawn_agent(name)
    name = resolve(target)
    if not name:
        sys.stderr.write("can't find session: %s\\n" % target)
        raise SystemExit(1)
    if (work / 'client-fails').exists():
        # Сессия жива, а клиент вышел сам, не подключившись.
        sys.stderr.write('open terminal failed\\n')
        raise SystemExit(1)
    (work / 'clients').open('a').write('%s %s\\n' % (name, os.ttyname(0)))
    swap = work / 'swap-owner-on-attach'
    if swap.exists():
        # Третья гонка: пока шло подключение, владельца в реестре не стало.
        Path(swap.read_text().strip()).unlink(missing_ok=True)
    first = '[подключена %s]\\r\\n' % name
else:
    name = sys.argv[sys.argv.index('-s') + 1]
    if (work / 'vanish-before-attach').exists() and known(name):
        # Та же гонка для new-session -A: сессии не стало до подключения.
        names.remove(name)
        registry.write_text(''.join(item + '\\n' for item in names))
if attaching:
    pass
elif not known(name):
    # Сессия с живущим в ней агентом: он переживает уход клиента.
    agent = os.fork()
    if agent == 0:
        os.setsid()
        signal.signal(signal.SIGHUP, signal.SIG_IGN)
        while True:
            time.sleep(3600)
    (work / ('agent-%s.pid' % name)).write_text(str(agent))
    names.append(name)
    registry.write_text('\\n'.join(names) + '\\n')
    remember(name)
    first = '[создана %s]\\r\\n' % name
else:
    first = '[подключена %s]\\r\\n' % name


def note_size(number, frame):
    window = os.get_terminal_size(sys.stdin.fileno())
    (work / 'size.log').open('a').write('%dx%d\\n' % (window.columns, window.lines))


def attach_note(add):
    path = work / 'attached'
    names = path.read_text().split() if path.exists() else []
    if add and name not in names:
        names.append(name)
    if not add and name in names:
        names.remove(name)
    path.write_text('\\n'.join(names) + ('\\n' if names else ''))


def forget_client():
    # Имена pty переиспользуются: ушедший клиент не должен подтверждать чужой.
    clients = work / 'clients'
    if attaching and clients.exists():
        mine = '%s %s' % (name, os.ttyname(0))
        rows = [row for row in clients.read_text().splitlines() if row != mine]
        clients.write_text(''.join(row + '\\n' for row in rows))


def hangup(number, frame):
    forget_client()
    attach_note(False)
    (work / 'client.log').open('a').write('hup %s\\n' % name)
    raise SystemExit(0)


tty.setraw(sys.stdin.fileno())
attach_note(True)
signal.signal(signal.SIGWINCH, note_size)
signal.signal(signal.SIGHUP, hangup)
note_size(0, None)
sys.stdout.write(first)
sys.stdout.flush()
while True:
    try:
        data = os.read(sys.stdin.fileno(), 1024)
    except (OSError, InterruptedError):
        continue
    if not data:
        forget_client()
        break
    if data == b'MOUSE':
        os.write(sys.stdout.fileno(), b'\\x1b[?7;10')
        time.sleep(0.1)
        os.write(sys.stdout.fileno(), b'00;1006h' + 'кириллица'.encode())
        continue
    sys.stdout.write('эхо:' + data.decode('utf-8', 'replace'))
    sys.stdout.flush()
'''


class Bridge:
    """Порт virtio в миниатюре: сокет хоста ↔ устройство гостя."""

    def __init__(self, path):
        self.path = path
        self.listener = socket.socket(socket.AF_UNIX)
        self.listener.bind(path)
        self.listener.listen()
        self.master, self.slave = pty.openpty()
        for descriptor in (self.master, self.slave):
            tty.setraw(descriptor)
        # Без блокировки: иначе pump, пишущий в pty, который служба перестала
        # читать, повис бы в write и не заметил stop.
        os.set_blocking(self.master, False)
        self.device = os.ttyname(self.slave)
        self.stop = threading.Event()
        self.link = None
        self.server = threading.Thread(target=self.serve, daemon=True)
        self.server.start()

    def serve(self):
        # Соединения обслуживаются по одному, как и у порта virtio: второй
        # читатель устройства уводил бы кадры у действующего клиента.
        while not self.stop.is_set():
            try:
                self.listener.settimeout(0.2)
                link, _ = self.listener.accept()
            except (TimeoutError, socket.timeout):
                continue
            except OSError:
                return
            link.setblocking(False)
            self.link = link
            closed = threading.Event()
            threads = [threading.Thread(target=self.pump, args=(link, closed), daemon=True),
                       threading.Thread(target=self.drain, args=(link, closed), daemon=True)]
            for thread in threads:
                thread.start()
            for thread in threads:
                thread.join()
            self.link = None
            try:
                link.close()
            except OSError:
                pass

    def pump(self, link, closed):
        while not (self.stop.is_set() or closed.is_set()):
            readable, _, _ = select.select([link], [], [], 0.2)
            if not readable:
                continue
            try:
                data = link.recv(65536)
            except BlockingIOError:
                continue
            except OSError:
                break
            if not data:
                break
            if not self.write_all(data, closed):
                break
        closed.set()

    def write_all(self, data, closed):
        """Пишет в pty частями, пока не остановили: в write не зависает."""
        while data:
            if self.stop.is_set() or closed.is_set():
                return False
            if not select.select([], [self.master], [], 0.2)[1]:
                continue
            try:
                data = data[os.write(self.master, data):]
            except BlockingIOError:
                continue
            except OSError:
                return False
        return True

    def drain(self, link, closed):
        while not (self.stop.is_set() or closed.is_set()):
            readable, _, _ = select.select([self.master], [], [], 0.2)
            if not readable:
                continue
            try:
                data = os.read(self.master, 65536)
            except BlockingIOError:
                continue
            except OSError:
                break
            if not data:
                break
            while data and not (self.stop.is_set() or closed.is_set()):
                if not select.select([], [link], [], 0.2)[1]:
                    continue
                try:
                    data = data[link.send(data):]
                except BlockingIOError:
                    continue
                except OSError:
                    closed.set()
            if data:
                break
        closed.set()

    def close(self):
        """Останавливает мост и только потом закрывает его дескрипторы.

        Раньше дескрипторы закрывались, пока потоки pump и drain ещё крутились
        в своих select. Освободившийся номер тут же получал мост или сокет
        следующего теста, и поток старого моста читал из него чужие байты:
        запрос пропадал по дороге, служба ждала его в fill, а тест падал
        «служба не ответила». Потоки замечают stop не позже чем за 0,2 с:
        ни чтение, ни запись в них не блокируются. Если поток всё же не
        остановился, дескрипторы не закрываются вовсе — утечка лучше чужих
        байтов, — а тест падает с понятной причиной.
        """
        self.stop.set()
        self.server.join(timeout=5)
        if self.server.is_alive():
            raise AssertionError('мост не остановился: дескрипторы оставлены открытыми')
        for closing in (self.listener, self.link):
            try:
                if closing:
                    closing.close()
            except OSError:
                pass
        for descriptor in (self.master, self.slave):
            try:
                os.close(descriptor)
            except OSError:
                pass


class DirectSessionTest(unittest.TestCase):
    def setUp(self):
        self.terminals: set[int] = set()
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.work = Path(temp.name)
        self.state = self.work / 'tmux'
        self.state.mkdir()
        self.tmux = self.work / 'tmux-stub'
        self.tmux.write_text(FAKE_TMUX)
        self.tmux.chmod(0o755)
        self.socket_path = str(self.work / 'session.sock')
        # Пустой сокет serial-консоли: в него не должно уйти ни байта.
        self.serial = socket.socket(socket.AF_UNIX)
        self.addCleanup(self.serial.close)
        self.serial.bind(str(self.work / 'serial.sock'))
        self.serial.listen()
        self.bridge = None
        self.responder = None

    def start_guest(self, timeout='5', server=True, responder=RESPONDER, *, tmux=None,
                    environment=None, without_login_tty=False):
        """Поднимает мост и настоящую гостевую службу на его устройстве.

        without_login_tty запускает службу так, будто у Python нет
        os.login_tty (он появился только в 3.11): хост может гонять стенд на
        интерпретаторе старше гостевого.
        """
        if server:
            (self.state / 'server').touch()
        self.bridge = Bridge(self.socket_path)
        self.addCleanup(self.bridge.close)
        command = [sys.executable, '-I', str(responder)]
        if without_login_tty:
            command = [sys.executable, '-I', '-c',
                       'import os, runpy, sys\n'
                       'if hasattr(os, "login_tty"): del os.login_tty\n'
                       'sys.argv = [sys.argv[1]]\n'
                       'runpy.run_path(sys.argv[0], run_name="__main__")\n',
                       str(responder)]
        self.responder = subprocess.Popen(
            command,
            stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
            env=dict(environment or os.environ, AGENT_DOCKER_SESSION_PORT=self.bridge.device,
                     AGENT_DOCKER_TMUX=str(tmux or self.tmux),
                     AGENT_DOCKER_TMUX_SOCKET_PATH=str(self.state / 'atrice'),
                     AGENT_DOCKER_SESSION_TIMEOUT=timeout,
                     AGENT_DOCKER_CLAUDE_DIR=str(self.work / 'claude'),
                     AGENT_DOCKER_CLAUDE=str(self.claude_stub()),
                     FAKE_TMUX_STATE=str(self.state)))
        self.addCleanup(self.responder.stdout.close)
        self.addCleanup(self.stop_guest)
        return self.responder

    def stop_guest(self):
        if self.responder and self.responder.poll() is None:
            self.responder.kill()
            self.responder.wait(timeout=5)
        for pid_file in self.state.glob('agent-*.pid'):
            try:
                os.kill(int(pid_file.read_text()), signal.SIGKILL)
            except (OSError, ValueError):
                pass

    def environment(self):
        return dict(os.environ, AGENT_DOCKER_SESSION_SOCKET=self.socket_path)

    def claude_stub(self, flags=('--name', '--session-id', '--resume')):
        """Подставной claude: только справка с перечнем флагов."""
        stub = self.work / 'claude-stub'
        if not stub.exists():
            stub.write_text('#!/bin/sh\nprintf "%s\\n" ' +
                            ' '.join(shlex.quote('  %s <value>' % flag) for flag in flags) + '\n')
            stub.chmod(0o755)
        return stub

    def open_session(
        self, name: str, token: str = '', *, mouse: str = 'app', resume: tuple[str, ...] = (),
        extra: dict[str, str] | None = None, owned: bool = False,
    ) -> tuple[subprocess.Popen[bytes], int]:
        """Запускает хостовую половину на своём pty."""
        terminal, child = pty.openpty()
        self.terminals.add(terminal)
        self.addCleanup(self.close_terminal, terminal)
        self.resize(terminal, 40, 120)
        values = self.environment()
        values.update(extra or {})
        values['AGENT_DOCKER_CONSOLE_MOUSE'] = mouse
        if token:
            values['AGENT_DOCKER_SESSION_TOKEN'] = token
        with os.fdopen(child, 'rb', buffering=0) as slave:
            process = subprocess.Popen(
                [sys.executable, '-E', '-s', str(HOST), 'owned' if owned else 'open', '', name, *resume],
                stdin=slave, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, env=values,
            )
        self.addCleanup(process.stdout.close)
        self.addCleanup(process.wait, timeout=5)
        self.addCleanup(process.kill)
        return process, terminal

    def release(self, token):
        """Освобождение с хоста: так прибирает за собой ловушка manage.sh."""
        run = subprocess.run(
            [sys.executable, '-E', '-s', str(HOST), '--release', '', token],
            capture_output=True, text=True, timeout=30, env=self.environment())
        self.assertEqual(run.returncode, 0, run.stderr)
        return run

    def resize(self, terminal, lines, columns):
        import fcntl
        fcntl.ioctl(terminal, termios.TIOCSWINSZ,
                    struct.pack('HHHH', lines, columns, 0, 0))

    def probe(self):
        run = subprocess.run([sys.executable, '-E', '-s', str(HOST), 'probe'],
                             capture_output=True, text=True, timeout=20,
                             env=self.environment())
        self.assertEqual(run.returncode, 0, run.stderr)
        return json.loads(run.stdout)

    def ask(self, request, timeout=10, *, preceding=b''):
        """Одно управляющее сообщение службе напрямую, без хостовой половины.

        Ответ опознаётся по метке запроса, как это делает и хостовая половина:
        в порту может лежать кадр прошлой сессии (например её closed), и
        принять его за ответ своему запросу нельзя.
        """
        label = os.urandom(8).hex()
        with socket.socket(socket.AF_UNIX) as link:
            link.connect(self.socket_path)
            payload = json.dumps(dict(request, id=label)).encode()
            link.sendall(preceding + struct.pack('>BI', FRAME_CONTROL, len(payload)) + payload)
            link.settimeout(timeout)
            buffer = b''
            deadline = time.monotonic() + timeout
            while time.monotonic() < deadline:
                if len(buffer) >= 5:
                    kind, length = struct.unpack('>BI', buffer[:5])
                    if len(buffer) >= 5 + length:
                        message = buffer[5:5 + length]
                        buffer = buffer[5 + length:]
                        if kind != FRAME_CONTROL:
                            continue
                        answer = json.loads(message.decode())
                        if answer.get('id') not in (None, label):
                            continue
                        return answer
                chunk = link.recv(65536)
                if not chunk:
                    self.fail('служба закрыла порт без ответа')
                buffer += chunk
            self.fail('служба не ответила на запрос с меткой %s' % label)

    def read_until(self, process, needle, timeout=15):
        """Читает вывод до нужного куска, не залипая на пустом потоке.

        Чтение идёт через select: read1 на живом канале без данных ждёт
        бесконечно, и срок проверки тогда не наступает никогда.
        """
        collected = bytearray()
        deadline = time.monotonic() + timeout
        while needle not in collected and time.monotonic() < deadline:
            if not select.select([process.stdout], [], [], 0.2)[0]:
                continue
            chunk = process.stdout.read1(4096)
            if not chunk:
                break
            collected += chunk
        self.assertIn(needle, bytes(collected), bytes(collected))
        return bytes(collected)

    def wait_exit(self, process, timeout=5):
        try:
            return process.wait(timeout=timeout)
        except subprocess.TimeoutExpired:
            return None

    def close_terminal(self, terminal: int) -> None:
        if terminal in self.terminals:
            self.terminals.remove(terminal)
            os.close(terminal)

    def sessions(self):
        registry = self.state / 'sessions'
        return registry.read_text().split() if registry.exists() else []

    def attached(self, name):
        """Подключён ли клиент к сессии по данным подставного tmux."""
        attached = self.state / 'attached'
        return name in (attached.read_text().split() if attached.exists() else [])

    def alive(self, name):
        pid_file = self.state / ('agent-%s.pid' % name)
        if not pid_file.exists():
            return False
        try:
            os.kill(int(pid_file.read_text()), 0)
        except OSError:
            return False
        return True

    def wait_gone(self, pattern, timeout=10):
        """Ждёт условия: файлы стенда появляются не мгновенно."""
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            try:
                if pattern():
                    return True
            except (OSError, ValueError):
                pass
            time.sleep(0.05)
        return False

    def assertSerialUntouched(self):
        self.serial.settimeout(0.2)
        try:
            self.serial.accept()
        except (TimeoutError, socket.timeout):
            return
        self.fail('прямой вход не должен касаться serial-консоли')

    def test_creates_opens_and_reenters_without_serial(self):
        """Сценарий целиком: создать, открыть, выйти, вернуться, вторая сессия.

        Это и есть то, чего не умел прежний путь: сессия не просто создаётся в
        фоне, а сразу открывается, и всё это не касается serial-оболочки.
        """
        self.start_guest()
        self.assertEqual(self.probe(), {'api': 1, 'direct': 'ready'})

        first = 'claude-1111222233334444'
        process, terminal = self.open_session(first)
        self.read_until(process, 'Сессия создана'.encode())
        self.read_until(process, ('[создана %s]' % first).encode())
        self.assertEqual(self.sessions(), [first])
        self.assertTrue(self.alive(first))
        # Набранное доходит до клиента именно этой сессии.
        os.write(terminal, b'hello\r')
        self.read_until(process, 'эхо:hello'.encode())
        # Размер окна доходит до клиента живой сессии: pty здесь наш.
        self.resize(terminal, 50, 200)
        process.send_signal(signal.SIGWINCH)
        self.assertTrue(self.wait_gone(
            lambda: '200x50' in (self.state / 'size.log').read_text()),
            (self.state / 'size.log').read_text())
        # Ctrl+]: клиент отсоединён, сессия и агент живы.
        os.write(terminal, b'\x1d')
        self.assertEqual(process.wait(timeout=15), 0)
        self.assertTrue(self.wait_gone(
            lambda: 'hup %s' % first in (self.state / 'client.log').read_text()))
        self.assertEqual(self.sessions(), [first])
        self.assertTrue(self.alive(first))

        # Повторный вход в то же имя подключается, а не создаёт дубль.
        again, terminal = self.open_session(first)
        self.read_until(again, 'Сессия подключена'.encode())
        self.read_until(again, ('[подключена %s]' % first).encode())
        self.assertEqual(self.sessions(), [first])
        os.write(terminal, b'\x1d')
        self.assertEqual(again.wait(timeout=15), 0)

        # Вторая сессия рядом: обе живы и обе видны, прежний агент работает.
        second = 'claude-5555666677778888'
        other, terminal = self.open_session(second)
        self.read_until(other, ('[создана %s]' % second).encode())
        self.assertEqual(sorted(self.sessions()), sorted([first, second]))
        self.assertTrue(self.alive(first))
        self.assertTrue(self.alive(second))
        os.write(terminal, b'\x1d')
        self.assertEqual(other.wait(timeout=15), 0)
        self.assertEqual(sorted(self.sessions()), sorted([first, second]))
        # За весь сценарий в serial-консоль не ушло ни байта.
        self.assertSerialUntouched()

    def test_mouse_policy_preserves_native_selection(self) -> None:
        self.start_guest()
        for mouse, expected in (
            ('off', b'\x1b[?7h'),
            ('app', b'\x1b[?7;1000;1006h'),
        ):
            with self.subTest(mouse=mouse):
                process, terminal = self.open_session('claude-1111222233334444', mouse=mouse)
                try:
                    self.read_until(process, b'claude-1111222233334444]')
                    os.write(terminal, b'MOUSE')
                    result = self.read_until(process, 'кириллица'.encode())
                    self.assertIn(expected + 'кириллица'.encode(), result)
                finally:
                    os.write(terminal, b'\x1d')
                    self.assertEqual(process.wait(timeout=15), 0)
                with process.stdout:
                    self.assertIn(b'\x1b[?1000l', process.stdout.read())

    def test_surviving_relay_is_released_by_token(self):
        """Реле, пережившее своего клиента, освобождается с хоста по токену.

        Это и есть живой блокер: хостовый PTY закрыли без Ctrl+], клиент
        docker exec ушёл, а реле внутри контейнера осталось работать. Изнутри
        его уход не виден, keepalive продолжался, гостевая служба держала
        клиента tmux подключённым, сессия висела attached, а проверка пути
        отвечала silent — до ручного завершения процесса. Прежний тест смерти
        самого реле этого не воспроизводил.

        Проверяется весь путь: блокер воспроизводится, освобождение по токену
        его снимает без ручного kill, сессия и агент остаются живы, повторный
        вход проходит. Чужое живое подключение освобождение не трогает.
        """
        self.start_guest(timeout='30')
        token = 'a' * 32
        name = 'claude-7777888899990000'
        process, terminal = self.open_session(name, token=token)
        self.read_until(process, ('[создана %s]' % name).encode())
        self.assertEqual(self.sessions(), [name])

        # Клиент ушёл, а устройство терминала осталось открытым у нас: именно
        # так выглядит уход docker exec изнутри контейнера.
        self.assertIsNone(process.poll())
        self.assertEqual(self.probe(), {'api': 1, 'direct': 'silent'})
        self.assertTrue(self.attached(name))

        # Освобождение с чужим токеном ничего не делает.
        self.release('b' * 32)
        self.assertIsNone(process.poll())
        self.assertTrue(self.attached(name))

        # Освобождение с нашим токеном завершает ровно это реле.
        self.release(token)
        self.assertEqual(self.wait_exit(process, 15), 0)
        self.assertTrue(self.wait_gone(
            lambda: 'hup %s' % name in (self.state / 'client.log').read_text(), 15))
        self.assertTrue(self.wait_gone(lambda: not self.attached(name), 15))
        self.assertTrue(self.wait_gone(
            lambda: self.probe() == {'api': 1, 'direct': 'ready'}, 15))
        self.assertEqual(self.sessions(), [name])
        self.assertTrue(self.alive(name))

        # Повторный вход проходит без ручного завершения чего-либо.
        again, terminal = self.open_session(name, token='c' * 32)
        self.read_until(again, ('[подключена %s]' % name).encode())
        os.write(terminal, b'\x1d')
        self.assertEqual(self.wait_exit(again, 15), 0)

    def test_signal_detaches_client_at_once(self):
        """TERM и HUP уводят реле и сразу отсоединяют клиента сессии.

        Это путь ловушки manage.sh на самом хосте: ждать срока keepalive не
        нужно, служба получает кадр detach от уходящего реле.
        """
        self.start_guest(timeout='30')
        name = 'claude-1212343456567878'
        for number in (signal.SIGTERM, signal.SIGHUP):
            process, terminal = self.open_session(name)
            self.read_until(process, b'[')
            process.send_signal(number)
            self.assertEqual(self.wait_exit(process, 15), 0)
            self.assertTrue(self.wait_gone(lambda: not self.attached(name), 15))
            self.assertTrue(self.wait_gone(
                lambda: self.probe() == {'api': 1, 'direct': 'ready'}, 15))
            self.assertEqual(self.sessions(), [name])
            self.assertTrue(self.alive(name))
            self.close_terminal(terminal)

    def test_only_fixed_command_and_valid_names(self):
        """Произвольных команд путь не передаёт, имя проверяется.

        В запросе есть только имя по контракту канала и размеры окна, а argv
        клиента фиксирован в службе: подставной tmux записывает всё, с чем его
        звали, и там только проверка сервера, has-session и new-session -A.
        """
        self.start_guest()
        name = 'claude-9999aaaabbbbcccc'
        process, terminal = self.open_session(name)
        self.read_until(process, ('[создана %s]' % name).encode())
        os.write(terminal, b'\x1d')
        self.assertEqual(process.wait(timeout=15), 0)
        calls = (self.state / 'argv.log').read_text().splitlines()
        socket_path = str(self.state / 'atrice')
        self.assertEqual(calls, [
            '-N -S %s show-options -s exit-empty' % socket_path,
            '-N -S %s has-session -t =%s' % (socket_path, name),
            '-N -S %s new-session -A -s %s -- claude' % (socket_path, name)])
        for bad in ('', 'имя с пробелом', 'claude;rm -rf /', '-с-дефиса', 'a' * 65):
            refused, _ = self.open_session(bad)
            self.read_until(refused, 'Имя сессии не подходит'.encode())
            self.assertEqual(refused.wait(timeout=15), 1)
        self.assertEqual((self.state / 'argv.log').read_text().splitlines(), calls)
        # Операция в кадре типизирована: ничего, кроме ping и open, служба не
        # принимает, а произвольной команды в протоколе нет вовсе.
        for request in ({'api': 1, 'op': 'exec', 'cmd': 'rm -rf /'},
                        {'api': 1, 'op': 'send-keys', 'session': name, 'keys': 'q'},
                        {'api': 2, 'op': 'open', 'session': name}):
            answer = self.ask(request)
            self.assertIs(answer.get('ok'), False, answer)
            self.assertIn(answer.get('error'),
                          ('операция не поддержана', 'версия протокола не та'), answer)
        self.assertEqual((self.state / 'argv.log').read_text().splitlines(), calls)

    def conversation(self, conversation, cwd):
        """Транскрипт разговора там, где его держит Claude Code."""
        folder = self.work / 'claude' / 'projects' / ''.join(
            ch if ch.isascii() and ch.isalnum() else '-' for ch in cwd)
        folder.mkdir(parents=True, exist_ok=True)
        (folder / (conversation + '.jsonl')).write_text(
            json.dumps({'type': 'user', 'cwd': cwd, 'sessionId': conversation,
                        'message': 'текст переписки'}) + '\n')
        (self.work / 'claude' / 'sessions').mkdir(parents=True, exist_ok=True)

    def register(self, conversation, pid, session):
        """Запись реестра живого Claude Code для процесса pid."""
        started = Path('/proc/%d/stat' % pid).read_text().rsplit(')', 1)[1].split()[19]
        (self.work / 'claude' / 'sessions' / ('%d.json' % pid)).write_text(json.dumps(
            {'pid': pid, 'sessionId': conversation, 'procStart': started,
             'tmux': session + ':@1.%1'}))

    def test_resume_runs_exact_conversation_in_its_directory(self):
        """Возобновление: claude --resume с точным ID в каталоге разговора.

        Повторный вход подключается к той же сессии, а не запускает второй
        claude --resume; разговор, идущий в другой сессии, не дублируется.
        """
        self.start_guest()
        conversation = 'aaaaaaaa-1111-4111-8111-111111111111'
        cwd = self.work / 'projects' / 'atrice.audit'
        cwd.mkdir(parents=True)
        self.conversation(conversation, str(cwd))
        name = 'resume-' + conversation
        process, terminal = self.open_session(name, resume=(conversation, str(cwd)))
        self.read_until(process, ('[подключена %s]' % name).encode())
        os.write(terminal, b'\x1d')
        self.assertEqual(process.wait(timeout=15), 0)
        socket_path = str(self.state / 'atrice')
        calls = (self.state / 'argv.log').read_text().splitlines()
        # Создание без -A, затем подключение без создания — по точному
        # идентификатору созданной сессии, а не по имени.
        self.assertIn('-N -S %s new-session -d -P -F #{session_id} -s %s -x 120 -y 40 -c %s '
                      '-- claude --resume %s' % (socket_path, name, cwd, conversation), calls)
        self.assertIn('-N -S %s attach-session -t $0' % socket_path, calls)
        self.assertFalse([call for call in calls if 'new-session -A' in call])
        # Повторный вход, пока разговор идёт в этой же сессии: подключение
        # к той же сессии по её идентификатору.
        agent = int(next(self.state.glob('agent-*.pid')).read_text())
        self.register(conversation, agent, name)
        again, terminal = self.open_session(name, resume=(conversation, str(cwd)))
        self.read_until(again, ('[подключена %s]' % name).encode())
        self.assertEqual(self.sessions(), [name])
        os.write(terminal, b'\x1d')
        self.assertEqual(again.wait(timeout=15), 0)
        calls = (self.state / 'argv.log').read_text().splitlines()
        self.assertEqual(calls.count('-N -S %s attach-session -t $0' % socket_path), 2)
        # Тот же разговор идёт в другой сессии: второго запуска нет.
        self.register(conversation, agent, 'claude-1111222233334444')
        before = (self.state / 'argv.log').read_text()
        refused, _ = self.open_session(name, resume=(conversation, str(cwd)))
        self.read_until(refused, 'уже идёт в сессии claude-1111222233334444'.encode())
        self.assertEqual(refused.wait(timeout=15), 1)
        self.assertNotIn('new-session', (self.state / 'argv.log').read_text()[len(before):])
        self.assertSerialUntouched()

    def test_resume_refuses_mismatched_requests(self):
        """Идентификатор, имя и каталог сверяются гостем до запуска tmux."""
        self.start_guest()
        conversation = 'bbbbbbbb-2222-4222-8222-222222222222'
        cwd = self.work / 'projects' / 'one'
        cwd.mkdir(parents=True)
        other = self.work / 'projects' / 'two'
        other.mkdir(parents=True)
        self.conversation(conversation, str(cwd))
        name = 'resume-' + conversation
        cases = [
            ({'session': name, 'resume': 'not-an-id', 'cwd': str(cwd)}, 'идентификатор разговора не подходит'),
            ({'session': 'claude-1111222233334444', 'resume': conversation, 'cwd': str(cwd)},
             'имя сессии возобновления не совпадает'),
            ({'session': name, 'resume': conversation, 'cwd': str(other)}, 'не подтверждён'),
            ({'session': name, 'resume': conversation, 'cwd': 'relative'}, 'каталог разговора не подходит'),
        ]
        for request, error in cases:
            answer = self.ask(dict({'api': 1, 'op': 'resume'}, **request))
            self.assertIs(answer.get('ok'), False, answer)
            self.assertIn(error, answer.get('error', ''))
        # Каталог разговора удалён: это объясняется, а не запускается где придётся.
        cwd.rmdir()
        answer = self.ask({'api': 1, 'op': 'resume', 'session': name, 'resume': conversation,
                           'cwd': str(cwd)})
        self.assertIn('рабочего каталога разговора больше нет', answer.get('error', ''))
        self.assertNotIn('new-session', (self.state / 'argv.log').read_text())
        # Поля возобновления в open — отказ, а не молчаливый новый разговор.
        answer = self.ask({'api': 1, 'op': 'open', 'session': name, 'resume': conversation,
                           'cwd': str(other)})
        self.assertIn('нужны resume или create', answer.get('error', ''))

    def test_new_session_gets_native_name_and_exact_id(self):
        """Новая сессия: claude --session-id и --name, имя — одним аргументом."""
        self.start_guest()
        name = 'claude-0123456789abcdef'
        created = 'dddddddd-4444-4444-8444-444444444444'
        process, terminal = self.open_session(name, extra={
            'AGENT_DOCKER_SESSION_ID': created, 'AGENT_DOCKER_SESSION_TITLE': '-Аудит Git-шлюза'})
        self.read_until(process, ('[подключена %s]' % name).encode())
        os.write(terminal, b'\x1d')
        self.assertEqual(process.wait(timeout=15), 0)
        calls = (self.state / 'argv.log').read_text().splitlines()
        self.assertIn('-N -S %s new-session -d -P -F #{session_id} -s %s -x 120 -y 40 -- claude '
                      '--session-id=%s --name=-Аудит Git-шлюза' % (self.state / 'atrice', name, created),
                      calls)

    def test_old_claude_without_flags_starts_plain(self):
        """Claude без --name и --session-id запускается как прежде, без флагов."""
        self.claude_stub(flags=('--resume',))
        self.start_guest()
        name = 'claude-fedcba9876543210'
        process, terminal = self.open_session(name, extra={
            'AGENT_DOCKER_SESSION_ID': 'dddddddd-4444-4444-8444-444444444444',
            'AGENT_DOCKER_SESSION_TITLE': 'Аудит'})
        self.read_until(process, ('[подключена %s]' % name).encode())
        os.write(terminal, b'\x1d')
        self.assertEqual(process.wait(timeout=15), 0)
        self.assertIn('-N -S %s new-session -d -P -F #{session_id} -s %s -x 120 -y 40 -- claude'
                      % (self.state / 'atrice', name),
                      (self.state / 'argv.log').read_text().splitlines())

    def test_bad_name_or_id_is_refused_before_tmux(self):
        self.start_guest()
        for request, error in (
                ({'title': 'a\x1b[2J'}, 'имя сессии не подходит'),
                ({'title': 'я' * 49}, 'имя сессии не подходит'),
                ({'conversation': '../x'}, 'идентификатор новой сессии не подходит')):
            answer = self.ask(dict({'api': 1, 'op': 'create', 'session': 'claude-0000111122223333'},
                                   **request))
            self.assertIs(answer.get('ok'), False, answer)
            self.assertEqual(answer.get('error'), error)
        self.assertNotIn('new-session', (self.state / 'argv.log').read_text())

    # --- Регрессии хостового ревью -----------------------------------------

    def argv_log(self):
        path = self.state / 'argv.log'
        return path.read_text() if path.exists() else ''

    def test_old_service_refuses_resume_before_starting(self):
        """Служба 0.1.0: обычный вход работает, resume отказан до запуска."""
        self.start_guest(responder=RESPONDER_010)
        conversation = 'aaaaaaaa-1111-4111-8111-111111111111'
        cwd = self.work / 'projects' / 'one'
        cwd.mkdir(parents=True)
        self.conversation(conversation, str(cwd))
        plain = 'claude-1111222233334444'
        process, terminal = self.open_session(plain)
        self.read_until(process, ('[создана %s]' % plain).encode())
        os.write(terminal, b'\x1d')
        self.assertEqual(process.wait(timeout=15), 0)
        before = self.argv_log()
        refused, _ = self.open_session('resume-' + conversation, resume=(conversation, str(cwd)))
        self.read_until(refused, 'не умеет продолжать разговоры'.encode())
        self.assertEqual(refused.wait(timeout=15), 1)
        self.assertNotIn('new-session', self.argv_log()[len(before):])

    def test_old_service_create_does_not_claim_name(self):
        """Служба 0.1.0 не знает имени и ID: хост говорит это прямо."""
        self.start_guest(responder=RESPONDER_010)
        name = 'claude-0123456789abcdef'
        process, terminal = self.open_session(name, extra={
            'AGENT_DOCKER_SESSION_ID': 'dddddddd-4444-4444-8444-444444444444',
            'AGENT_DOCKER_SESSION_TITLE': 'Аудит'})
        output = self.read_until(process, ('[создана %s]' % name).encode())
        self.assertIn('имя и идентификатор не переданы'.encode(), output)
        os.write(terminal, b'\x1d')
        self.assertEqual(process.wait(timeout=15), 0)

    def test_resume_checks_transcript_record_not_folder_key(self):
        """Ключ каталога совпадает у разных путей: решает запись транскрипта."""
        self.start_guest()
        conversation = 'bbbbbbbb-2222-4222-8222-222222222222'
        real = self.work / 'w' / 'a.b'
        twin = self.work / 'w' / 'a-b'
        real.mkdir(parents=True)
        twin.mkdir(parents=True)
        self.conversation(conversation, str(real))
        name = 'resume-' + conversation
        answer = self.ask({'api': 1, 'op': 'resume', 'session': name, 'resume': conversation,
                           'cwd': str(twin)})
        self.assertIs(answer.get('ok'), False, answer)
        self.assertIn('не подтверждён', answer.get('error', ''))
        # Запись с чужим sessionId в файле с нашим именем — тоже не подтверждение.
        other = 'cccccccc-3333-4333-8333-333333333333'
        folder = self.work / 'claude' / 'projects' / re.sub(r'[^A-Za-z0-9]', '-', str(real))
        (folder / (other + '.jsonl')).write_text(json.dumps(
            {'type': 'user', 'cwd': str(real), 'sessionId': conversation}) + '\n')
        answer = self.ask({'api': 1, 'op': 'resume', 'session': 'resume-' + other, 'resume': other,
                           'cwd': str(real)})
        self.assertIn('не подтверждён', answer.get('error', ''))
        # Недоступный транскрипт: подтверждения нет, отказ.
        transcript = folder / (conversation + '.jsonl')
        transcript.chmod(0)
        self.addCleanup(transcript.chmod, 0o600)
        if not os.access(transcript, os.R_OK):
            answer = self.ask({'api': 1, 'op': 'resume', 'session': name, 'resume': conversation,
                               'cwd': str(real)})
            self.assertIn('не подтверждён', answer.get('error', ''))
        self.assertNotIn('new-session', self.argv_log())

    def test_resume_needs_confirmed_ownership(self):
        """Без реестра и при занятом имени с неизвестной связью — отказ."""
        self.start_guest()
        conversation = 'eeeeeeee-5555-4555-8555-555555555555'
        cwd = self.work / 'projects' / 'own'
        cwd.mkdir(parents=True)
        self.conversation(conversation, str(cwd))
        name = 'resume-' + conversation
        request = {'api': 1, 'op': 'resume', 'session': name, 'resume': conversation, 'cwd': str(cwd)}
        registry = self.work / 'claude' / 'sessions'
        registry.rmdir()
        answer = self.ask(request)
        self.assertIs(answer.get('ok'), False, answer)
        self.assertIn('нельзя подтвердить', answer.get('error', ''))
        registry.mkdir()
        # Опрос tmux отказал: работающий разговор не исключён.
        (self.state / 'list-fails').touch()
        answer = self.ask(request)
        self.assertIn('tmux', answer.get('error', ''))
        (self.state / 'list-fails').unlink()
        # Имя уже занято, а реестр не связывает его с разговором.
        (self.state / 'sessions').write_text(name + '\n')
        answer = self.ask(request)
        self.assertIn('связь с разговором не подтверждена', answer.get('error', ''))
        self.assertNotIn('new-session', self.argv_log())

    def test_resume_reattaches_by_confirmed_id(self):
        """Повторный вход по подтверждённому реестром ID подключает, не дублирует."""
        self.start_guest()
        conversation = 'ffffffff-6666-4666-8666-666666666666'
        cwd = self.work / 'projects' / 'again'
        cwd.mkdir(parents=True)
        self.conversation(conversation, str(cwd))
        name = 'resume-' + conversation
        process, terminal = self.open_session(name, resume=(conversation, str(cwd)))
        self.read_until(process, ('[подключена %s]' % name).encode())
        os.write(terminal, b'\x1d')
        self.assertEqual(process.wait(timeout=15), 0)
        agent = int(next(self.state.glob('agent-*.pid')).read_text())
        self.register(conversation, agent, name)
        again, terminal = self.open_session(name, resume=(conversation, str(cwd)))
        self.read_until(again, ('[подключена %s]' % name).encode())
        os.write(terminal, b'\x1d')
        self.assertEqual(again.wait(timeout=15), 0)
        # Создана одна сессия, подключений два: второго claude нет.
        self.assertEqual(self.argv_log().count('new-session'), 1)
        self.assertEqual(self.argv_log().count('attach-session'), 2)
        self.assertEqual(self.sessions(), [name])

    def test_resume_rejects_special_and_linked_transcripts(self):
        """Ссылка вместо транскрипта и FIFO не читаются и не блокируют службу."""
        self.start_guest()
        conversation = '99999999-7777-4777-8777-777777777777'
        cwd = self.work / 'projects' / 'special'
        cwd.mkdir(parents=True)
        folder = self.work / 'claude' / 'projects' / re.sub(r'[^A-Za-z0-9]', '-', str(cwd))
        folder.mkdir(parents=True)
        (self.work / 'claude' / 'sessions').mkdir(parents=True, exist_ok=True)
        outside = self.work / 'outside.jsonl'
        outside.write_text(json.dumps({'cwd': str(cwd), 'sessionId': conversation}) + '\n')
        (folder / (conversation + '.jsonl')).symlink_to(outside)
        request = {'api': 1, 'op': 'resume', 'session': 'resume-' + conversation,
                   'resume': conversation, 'cwd': str(cwd)}
        self.assertIn('не подтверждён', self.ask(request).get('error', ''))
        (folder / (conversation + '.jsonl')).unlink()
        os.mkfifo(folder / (conversation + '.jsonl'))
        started = time.monotonic()
        self.assertIn('не подтверждён', self.ask(request, timeout=5).get('error', ''))
        self.assertLess(time.monotonic() - started, 4)
        self.assertNotIn('new-session', self.argv_log())

    def test_long_path_is_refused_with_clear_message(self):
        """Путь длиннее предела протокола отказан понятно, до службы."""
        self.start_guest()
        conversation = 'abababab-8888-4888-8888-888888888888'
        refused, _ = self.open_session('resume-' + conversation,
                                       resume=(conversation, '/' + 'x' * 1100))
        self.read_until(refused, 'длиннее'.encode())
        self.assertEqual(refused.wait(timeout=15), 1)

    def test_output_sent_with_acknowledgement_is_shown_at_once(self):
        """Вывод, пришедший одним куском с ok, показывается сразу."""
        server = socket.socket(socket.AF_UNIX)
        server.bind(self.socket_path)
        server.listen(1)
        self.addCleanup(server.close)
        hold = threading.Event()

        def answer():
            connection, _ = server.accept()
            with connection:
                data = connection.recv(65536)
                length = struct.unpack('>BI', data[:5])[1]
                label = json.loads(data[5:5 + length]).get('id')
                ok = json.dumps({'api': 1, 'ok': True, 'id': label, 'session': 'x',
                                 'created': False}).encode()
                screen = 'экран сессии'.encode()
                connection.sendall(struct.pack('>BI', FRAME_CONTROL, len(ok)) + ok +
                                   struct.pack('>BI', FRAME_DATA, len(screen)) + screen)
                hold.wait(10)

        thread = threading.Thread(target=answer, daemon=True)
        thread.start()
        self.addCleanup(hold.set)
        process, terminal = self.open_session('claude-0000111122223333')
        self.read_until(process, 'экран сессии'.encode(), timeout=0.8)
        os.write(terminal, b'\x1d')
        hold.set()
        process.wait(timeout=15)

    def test_guest_refusal_is_sanitized(self):
        """Управляющие символы из отказа гостя не попадают в терминал хоста."""
        server = socket.socket(socket.AF_UNIX)
        server.bind(self.socket_path)
        server.listen(1)
        self.addCleanup(server.close)

        def refuse():
            connection, _ = server.accept()
            with connection:
                data = connection.recv(65536)
                length = struct.unpack('>BI', data[:5])[1]
                label = json.loads(data[5:5 + length]).get('id')
                payload = json.dumps({'api': 1, 'ok': False, 'id': label,
                                      'error': 'плохо\x1b]0;взлом\x07\x1b[2J\x9b31m'}).encode()
                connection.sendall(struct.pack('>BI', FRAME_CONTROL, len(payload)) + payload)

        thread = threading.Thread(target=refuse, daemon=True)
        thread.start()
        process, _ = self.open_session('claude-0000111122223333')
        output = self.read_until(process, 'отказал'.encode())
        process.wait(timeout=15)
        output += process.stdout.read() or b''
        thread.join(timeout=5)
        self.assertIn('плохо'.encode(), output)
        for raw in (b'\x1b]0', b'\x07', b'\x1b[2J', '\x9b'.encode()):
            self.assertNotIn(raw, output)

    # --- Повторное ревью: гонки, глубокий cwd, предел в байтах -------------

    def resumable(self, conversation, cwd=None):
        cwd = cwd or self.work / 'projects' / conversation[:8]
        cwd.mkdir(parents=True, exist_ok=True)
        self.conversation(conversation, str(cwd))
        return {'api': 1, 'op': 'resume', 'session': 'resume-' + conversation,
                'resume': conversation, 'cwd': str(cwd)}

    def test_race_name_taken_after_check_is_refused(self):
        """Имя заняли между проверкой и запуском: отказ, а не ok к чужой сессии."""
        self.start_guest()
        (self.state / 'occupy-before-create').touch()
        resume = self.resumable('12121212-1111-4111-8111-111111111111')
        answer = self.ask(resume)
        self.assertIs(answer.get('ok'), False, answer)
        self.assertIn('уже занята', answer.get('error', ''))
        create = {'api': 1, 'op': 'create', 'session': 'claude-4444555566667777'}
        answer = self.ask(create)
        self.assertIs(answer.get('ok'), False, answer)
        self.assertIn('уже занята', answer.get('error', ''))
        log = self.argv_log()
        self.assertNotIn('attach-session', log)
        self.assertNotIn('new-session -A', log)

    def test_race_confirmed_session_vanished_is_refused(self):
        """Подтверждённая сессия исчезла перед подключением: отказ, новой нет."""
        self.start_guest()
        conversation = '34343434-2222-4222-8222-222222222222'
        resume = self.resumable(conversation)
        name = resume['session']
        process, terminal = self.open_session(name, resume=(conversation, resume['cwd']))
        self.read_until(process, (' %s]' % name).encode())
        os.write(terminal, b'\x1d')
        self.assertEqual(process.wait(timeout=15), 0)
        agent = int(next(self.state.glob('agent-*.pid')).read_text())
        self.register(conversation, agent, name)
        (self.state / 'vanish-before-attach').touch()
        before = self.argv_log()
        answer = self.ask(resume)
        self.assertIs(answer.get('ok'), False, answer)
        self.assertIn('уже нет', answer.get('error', ''))
        self.assertNotIn('new-session', self.argv_log()[len(before):])
        self.assertNotIn(name, self.sessions())

    def test_race_owner_changed_during_attach_is_refused(self):
        """Владелец сменился между проверкой и подключением: клиент отключён, отказ."""
        self.start_guest()
        conversation = '45454545-6666-4666-8666-666666666666'
        resume = self.resumable(conversation)
        name = resume['session']
        process, terminal = self.open_session(name, resume=(conversation, resume['cwd']))
        self.read_until(process, (' %s]' % name).encode())
        os.write(terminal, b'\x1d')
        self.assertEqual(process.wait(timeout=15), 0)
        agent = int(next(self.state.glob('agent-*.pid')).read_text())
        self.register(conversation, agent, name)
        record = self.work / 'claude' / 'sessions' / ('%d.json' % agent)
        (self.state / 'swap-owner-on-attach').write_text(str(record))
        answer = self.ask(resume)
        self.assertIs(answer.get('ok'), False, answer)
        self.assertIn('сменился во время подключения', answer.get('error', ''))
        self.assertTrue(self.wait_gone(lambda: not self.attached(name)))
        self.assertTrue(self.alive(name))

    def test_race_reserved_open_never_creates(self):
        """open имени resume-<uuid> только подключается к точному ID сессии.

        Сессия есть — подключение к ней по идентификатору, без new-session -A.
        Сессия исчезла между проверкой и подключением — отказ, а не новый
        claude под зарезервированным именем.
        """
        self.start_guest()
        conversation = '56565656-7777-4777-8777-777777777777'
        resume = self.resumable(conversation)
        name = resume['session']
        process, terminal = self.open_session(name, resume=(conversation, resume['cwd']))
        self.read_until(process, (' %s]' % name).encode())
        os.write(terminal, b'\x1d')
        self.assertEqual(process.wait(timeout=15), 0)
        before = self.argv_log()
        again, terminal = self.open_session(name)
        self.read_until(again, ('[подключена %s]' % name).encode())
        os.write(terminal, b'\x1d')
        self.assertEqual(again.wait(timeout=15), 0)
        log = self.argv_log()[len(before):]
        self.assertIn('attach-session -t $0', log)
        self.assertNotIn('new-session', log)
        (self.state / 'vanish-before-attach').touch()
        before = self.argv_log()
        answer = self.ask({'api': 1, 'op': 'open', 'session': name})
        self.assertIs(answer.get('ok'), False, answer)
        self.assertIn('уже нет', answer.get('error', ''))
        self.assertNotIn('new-session', self.argv_log()[len(before):])
        self.assertNotIn(name, self.sessions())

    def test_race_same_name_replacement_before_id_is_refused(self):
        """Одноимённая подмена до считывания ID: отказ, к чужой сессии не подключаемся.

        Владелец по реестру ещё жив и в записи стоит то же имя, но сессию под
        этим именем уже заменили другой. Совпадение имени — не доказательство:
        владелец проверяется по процессу точного ID сессии, к которой идёт
        подключение.
        """
        self.start_guest()
        conversation = '67676767-8888-4888-8888-888888888888'
        resume = self.resumable(conversation)
        name = resume['session']
        process, terminal = self.open_session(name, resume=(conversation, resume['cwd']))
        self.read_until(process, (' %s]' % name).encode())
        os.write(terminal, b'\x1d')
        self.assertEqual(process.wait(timeout=15), 0)
        owner = int((self.state / ('agent-%s.pid' % name)).read_text())
        self.addCleanup(lambda: os.kill(owner, signal.SIGKILL))
        self.register(conversation, owner, name)
        (self.state / 'rename-before-id').write_text(name)
        before = self.argv_log()
        answer = self.ask(resume)
        self.assertIs(answer.get('ok'), False, answer)
        self.assertIn('владел', answer.get('error', ''))
        self.assertNotIn('attach-session', self.argv_log()[len(before):])
        self.assertFalse(self.attached(name))

    def test_resume_owner_outside_target_session_is_refused(self):
        """Устаревший реестр: живой владелец не в этой сессии — отказ без подключения."""
        self.start_guest()
        conversation = '78787878-9999-4999-8999-999999999999'
        resume = self.resumable(conversation)
        name = resume['session']
        process, terminal = self.open_session(name, resume=(conversation, resume['cwd']))
        self.read_until(process, (' %s]' % name).encode())
        os.write(terminal, b'\x1d')
        self.assertEqual(process.wait(timeout=15), 0)
        # Запись реестра называет эту сессию, но процесс — не её агент.
        stranger = subprocess.Popen(['sleep', '60'])
        self.addCleanup(stranger.wait, timeout=5)
        self.addCleanup(stranger.kill)
        self.register(conversation, stranger.pid, name)
        before = self.argv_log()
        answer = self.ask(resume)
        self.assertIs(answer.get('ok'), False, answer)
        self.assertIn('владел', answer.get('error', ''))
        self.assertNotIn('attach-session', self.argv_log()[len(before):])
        self.assertNotIn('new-session', self.argv_log()[len(before):])

    def test_resume_finds_deep_cwd_in_short_folder(self):
        """Глубокий cwd: ключ каталога длиннее 255 байт, транскрипт в короткой папке."""
        self.start_guest()
        conversation = '56565656-3333-4333-8333-333333333333'
        cwd = self.work / 'deep'
        for index in range(4):
            cwd = cwd / ('уровень-%d-' % index + 'к' * 60)
        cwd.mkdir(parents=True)
        self.assertGreater(len(re.sub(r'[^A-Za-z0-9]', '-', str(cwd)).encode()), 255)
        self.assertLessEqual(len(str(cwd).encode()), 1024)
        folder = self.work / 'claude' / 'projects' / '-deep-short-1a2b3c'
        folder.mkdir(parents=True)
        (folder / (conversation + '.jsonl')).write_text(json.dumps(
            {'type': 'user', 'cwd': str(cwd), 'sessionId': conversation}, ensure_ascii=False) + '\n')
        (self.work / 'claude' / 'sessions').mkdir(parents=True, exist_ok=True)
        name = 'resume-' + conversation
        process, terminal = self.open_session(name, resume=(conversation, str(cwd)))
        self.read_until(process, ('[подключена %s]' % name).encode())
        os.write(terminal, b'\x1d')
        self.assertEqual(process.wait(timeout=15), 0)
        self.assertIn('-c %s -- claude --resume %s' % (cwd, conversation), self.argv_log())

    def test_path_limit_counts_utf8_bytes(self):
        """600 кириллических символов — 1200 байт: отказ до службы."""
        self.start_guest()
        conversation = '78787878-4444-4444-8444-444444444444'
        refused, _ = self.open_session('resume-' + conversation,
                                       resume=(conversation, '/' + 'ж' * 600))
        self.read_until(refused, 'длиннее 1024 байт'.encode())
        self.assertEqual(refused.wait(timeout=15), 1)
        self.assertNotIn('resume', self.argv_log())

    def test_escaped_path_fits_control_frame(self):
        """Путь в 1024 байта из кавычек удваивается в JSON, но кадр проходит."""
        self.start_guest()
        conversation = '89898989-5555-4555-8555-555555555555'
        cwd = '/' + '"\\' * 511 + 'x'
        self.assertEqual(len(cwd.encode()), 1024)
        refused, _ = self.open_session('resume-' + conversation, resume=(conversation, cwd))
        output = self.read_until(refused, 'не подтверждён'.encode())
        self.assertNotIn('версия протокола'.encode(), output)
        self.assertEqual(refused.wait(timeout=15), 1)

    def test_absent_and_silent_paths_are_distinct(self):
        """Нет порта и нет службы — разные состояния, и оба не ломают вход."""
        # Порта нет вовсе: гость запущен прежней сборкой.
        self.assertEqual(self.probe(), {'api': 1, 'direct': 'absent'})
        process, _ = self.open_session('claude-0000111122223333')
        self.read_until(process, 'Прямого пути в сессии у этого гостя нет'.encode())
        self.assertEqual(process.wait(timeout=15), 1)
        # Порт есть, службы нет: отвечать некому.
        self.bridge = Bridge(self.socket_path)
        self.addCleanup(self.bridge.close)
        self.assertEqual(self.probe(), {'api': 1, 'direct': 'silent'})

    def test_first_request_after_disconnected_host_is_answered(self):
        self.check_first_request_after_disconnect()

    def test_first_request_buffered_after_detach_is_answered(self):
        payload = b'{"api":1,"op":"detach"}'
        detach = struct.pack('>BI', FRAME_CONTROL, len(payload)) + payload
        self.check_first_request_after_disconnect(detach)

    def test_first_create_after_disconnected_host_is_answered(self):
        self.check_first_request_after_disconnect(request={
            'api': 1, 'op': 'create', 'session': 'claude-0222333344445555',
            'conversation': 'dddddddd-4444-4444-8444-444444444444'})

    def test_first_create_buffered_after_detach_is_answered(self):
        payload = b'{"api":1,"op":"detach"}'
        detach = struct.pack('>BI', FRAME_CONTROL, len(payload)) + payload
        self.check_first_request_after_disconnect(detach, request={
            'api': 1, 'op': 'create', 'session': 'claude-0333444455556666'})

    def test_first_resume_after_disconnected_host_is_answered(self):
        conversation = 'aaaaaaaa-9999-4999-8999-999999999999'
        cwd = self.work / 'projects' / 'handoff'
        cwd.mkdir(parents=True)
        self.conversation(conversation, str(cwd))
        self.check_first_request_after_disconnect(request={
            'api': 1, 'op': 'resume', 'session': 'resume-' + conversation,
            'resume': conversation, 'cwd': str(cwd)})

    def check_first_request_after_disconnect(self, preceding=b'', request=None):
        self.start_guest(timeout='30')
        name = 'claude-0111222233334444'
        process, terminal = self.open_session(name)
        try:
            self.read_until(process, ('[создана %s]' % name).encode())
            process.kill()
            process.wait(timeout=5)
        finally:
            self.close_terminal(terminal)

        response = self.ask(request or {'api': 1, 'op': 'ping'}, timeout=6, preceding=preceding)
        self.assertIs(response.get('ok'), True, response)
        self.assertTrue(self.alive(name))
        self.assertFalse(self.attached(name))
        if request:
            self.assertTrue(self.wait_gone(lambda: request['session'] in self.sessions()))

    def test_lost_open_acknowledgement_releases_tmux_client(self):
        spec = importlib.util.spec_from_file_location('session_responder', RESPONDER)
        responder = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(responder)
        port = Mock()
        port.take.return_value = (FRAME_CONTROL, b'{"api":1,"op":"open","session":"claude-1234"}')
        port.send.side_effect = responder.Gone
        with patch.object(responder, 'tmux_check', return_value=True), \
             patch.object(responder, 'start_client', return_value=(42, 17)), \
             patch.object(responder, 'finish') as finish:
            with self.assertRaises(responder.Gone):
                responder.serve(port)
        finish.assert_called_once_with(42, 17)

    @unittest.skipUnless(shutil.which('tmux'), 'нужен настоящий tmux')
    def test_tmux_server_unit_starts_cold_and_preserves_sessions(self):
        unit = (ROOT / 'v2' / 'atrice-tmux-server.service').read_text()
        command = next(line.removeprefix('ExecStart=') for line in unit.splitlines()
                       if line.startswith('ExecStart='))
        tmux, flag, _, *arguments = shlex.split(command)
        self.assertEqual(tmux, '/usr/bin/tmux')
        socket_path = str(self.state / 'atrice')
        # Путь в гостевом юните проверен выше. На стенде tmux может быть
        # установлен в домашнем каталоге без прав root.
        server = [shutil.which('tmux'), flag, socket_path]
        self.addCleanup(subprocess.run, [*server, 'kill-server'], check=False,
                        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=5)
        subprocess.run([*server, *arguments], check=True, timeout=5)
        name = 'atrice-unit-check'
        subprocess.run([*server, '-N', 'new-session', '-d', '-s', name, '--', 'sleep', '30'],
                       check=True, timeout=5)
        subprocess.run([*server, *arguments], check=True, timeout=5)
        subprocess.run([*server, '-N', 'has-session', '-t', '=' + name], check=True, timeout=5)
        subprocess.run([*server, '-N', 'kill-session', '-t', '=' + name], check=True, timeout=5)
        result = subprocess.run([*server, '-N', 'show-options', '-s', 'exit-empty'],
                                capture_output=True, text=True, check=True, timeout=5)
        self.assertEqual(result.stdout.strip(), 'exit-empty off')

    def test_missing_tmux_server_keeps_serial_fallback(self):
        self.start_guest(server=False)
        self.assertEqual(self.probe(), {'api': 1, 'direct': 'silent'})
        name = 'claude-0123456789abcdef'
        response = self.ask({'api': 1, 'op': 'open', 'session': name})
        self.assertIs(response.get('ok'), False)
        self.assertIn('сервер tmux недоступен', response.get('error'))
        self.assertNotIn('new-session', (self.state / 'argv.log').read_text())

    def test_lost_host_detaches_client_and_keeps_session(self):
        """Уход хоста без Ctrl+] отсоединяет клиента, сессия остаётся жить.

        Пропажа keepalive — единственный признак ухода: изнутри гостя уход
        клиента на порту virtio не виден. Сессия и агент при этом не трогаются.
        """
        self.start_guest(timeout='2')
        name = 'claude-ddddeeeeffff0000'
        process, terminal = self.open_session(name)
        self.read_until(process, ('[создана %s]' % name).encode())
        # Хостовый терминал закрыт без Ctrl+]: keepalive прекращается.
        process.kill()
        process.wait(timeout=10)
        self.close_terminal(terminal)
        self.assertTrue(self.wait_gone(
            lambda: 'hup %s' % name in (self.state / 'client.log').read_text(), 15))
        self.assertEqual(self.sessions(), [name])
        self.assertTrue(self.alive(name))
        # Путь снова свободен: служба не осталась внутри мёртвой сессии.
        # Прежде запросы нового клиента обновляли счётчик keepalive, сессия
        # жила вечно, и повторный вход становился невозможен совсем.
        self.assertTrue(self.wait_gone(
            lambda: self.probe() == {'api': 1, 'direct': 'ready'}, 20))
        # Следующий вход подключается к той же сессии.
        again, terminal = self.open_session(name)
        self.read_until(again, ('[подключена %s]' % name).encode())
        os.write(terminal, b'\x1d')
        self.assertEqual(again.wait(timeout=15), 0)

    # --- Хостовый прогон: интерпретатор и настоящий tmux -------------------

    def test_create_and_resume_work_without_os_login_tty(self):
        """Python без os.login_tty (до 3.11): create и повторный resume входят.

        Раньше клиент подключения настраивал терминал через os.login_tty. На
        интерпретаторе без него ребёнок падал до запуска tmux, а служба
        принимала его выход за пропажу сессии: «сессии уже нет».
        """
        self.start_guest(without_login_tty=True)
        name = 'claude-0123456789abcdef'
        process, terminal = self.open_session(name, extra={
            'AGENT_DOCKER_SESSION_ID': 'dddddddd-4444-4444-8444-444444444444'})
        self.read_until(process, ('[подключена %s]' % name).encode())
        os.write(terminal, b'\x1d')
        self.assertEqual(process.wait(timeout=15), 0)

        conversation = 'ffffffff-6666-4666-8666-666666666666'
        request = self.resumable(conversation)
        resume = request['session']
        for attempt in range(2):
            process, terminal = self.open_session(resume, resume=(conversation, request['cwd']))
            self.read_until(process, ('[подключена %s]' % resume).encode())
            os.write(terminal, b'\x1d')
            self.assertEqual(process.wait(timeout=15), 0)
            if attempt == 0:
                agent = int((self.state / ('agent-%s.pid' % resume)).read_text())
                self.register(conversation, agent, resume)
        self.assertEqual(self.argv_log().count('new-session'), 2)

    def test_early_client_exit_is_not_reported_as_missing_session(self):
        """Клиент вышел сразу, а сессия жива: отказ называет это, а не «уже нет»."""
        self.start_guest()
        (self.state / 'client-fails').touch()
        answer = self.ask({'api': 1, 'op': 'create', 'session': 'claude-0123456789abcdef'})
        self.assertIs(answer.get('ok'), False, answer)
        self.assertNotIn('уже нет', answer.get('error', ''))
        self.assertIn('клиент tmux', answer.get('error', ''))

    def test_attach_follows_exact_session_id_after_create(self):
        """Между созданием и входом имя пересоздали: входа в чужую сессию нет."""
        self.start_guest()
        (self.state / 'replace-before-attach').touch()
        name = 'claude-0123456789abcdef'
        answer = self.ask({'api': 1, 'op': 'create', 'session': name})
        self.assertIs(answer.get('ok'), False, answer)
        self.assertIn('уже нет', answer.get('error', ''))
        log = self.argv_log()
        self.assertIn('new-session -d -P -F #{session_id} -s %s' % name, log)
        self.assertNotIn('attach-session -t =%s' % name, log)
        self.assertFalse(self.attached(name))

    def test_bridge_stops_threads_before_closing_even_when_guest_is_stuck(self):
        """Служба не читает устройство: мост всё равно останавливается быстро.

        Прежде pump висел в блокирующем write в заполненный pty, join выходил
        по сроку, и дескрипторы закрывались под живым потоком.
        """
        bridge = Bridge(self.socket_path)
        with socket.socket(socket.AF_UNIX) as link:
            link.connect(self.socket_path)
            link.setblocking(False)
            sent = 0
            deadline = time.monotonic() + 2
            while time.monotonic() < deadline:
                try:
                    sent += link.send(b'x' * 65536)
                except BlockingIOError:
                    time.sleep(0.05)
            self.assertGreater(sent, 65536)
            started = time.monotonic()
            bridge.close()
            self.assertLess(time.monotonic() - started, 2)
        self.assertFalse(bridge.server.is_alive())

    def real_tmux(self):
        """Изолированный сервер настоящего tmux и тестовый агент вместо claude.

        Сервер свой: сокет во временном каталоге, без пользовательского
        конфига, с собственным HOME и без $TMUX вызвавшего. Агент печатает
        argv, каталог и локаль, а затем отвечает эхом на строки ввода.
        """
        binary = shutil.which('tmux')
        tools = self.work / 'bin'
        tools.mkdir()
        agent = tools / 'claude'
        agent.write_text(
            '#!/bin/sh\n'
            'printf "агент [%s] в %s\\n" "$*" "$PWD"\n'
            'while IFS= read -r line; do printf "эхо:%s\\n" "$line"; done\n')
        agent.chmod(0o755)
        environment = {key: value for key, value in os.environ.items()
                       if not key.startswith(('TMUX', 'LC_'))}
        environment.update(PATH='%s:%s' % (tools, os.environ.get('PATH', '/usr/bin:/bin')),
                           HOME=str(self.work), TERM='xterm-256color', LANG='C.UTF-8')
        server = [binary, '-f', '/dev/null', '-S', str(self.state / 'atrice')]
        self.addCleanup(subprocess.run, [*server, 'kill-server'], check=False, env=environment,
                        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=5)
        subprocess.run([*server, 'start-server', ';', 'set-option', '-s', 'exit-empty', 'off'],
                       check=True, timeout=5, env=environment, cwd=str(self.work))
        return binary, server, environment

    @unittest.skipUnless(shutil.which('tmux'), 'нужен настоящий tmux')
    def test_chat_attaches_only_to_confirmed_owner(self) -> None:
        binary, server, environment = self.real_tmux()
        self.start_guest(tmux=binary, environment=environment)
        conversation = 'dddddddd-4444-4444-8444-444444444444'
        name = 'claude-0123456789abcdef'
        command = [*server, 'new-session', '-d', '-s', name, '--', 'claude', '--session-id=' + conversation]
        subprocess.run(command, env=environment, timeout=5, check=True)
        panes = subprocess.check_output([*server, 'list-panes', '-t', '=' + name, '-F', '#{pane_pid}'],
                                        timeout=5, env=environment)
        self.conversation(conversation, str(self.work))
        denied, _ = self.open_session(name, resume=(conversation,), extra=environment, owned=True)
        self.assertNotEqual(denied.wait(timeout=10), 0)
        self.register(conversation, int(panes.strip()), name)
        master, slave = pty.openpty()
        self.addCleanup(os.close, master)
        self.addCleanup(os.close, slave)
        self.resize(master, 40, 120)
        foreign = subprocess.Popen([*server, 'attach-session', '-t', '=' + name], stdin=slave, stdout=slave,
                                   stderr=slave, env=environment)
        self.addCleanup(foreign.wait, timeout=5)
        self.addCleanup(foreign.kill)
        self.assertTrue(self.wait_gone(lambda: subprocess.check_output([*server, 'list-clients'], env=environment)))
        busy, _ = self.open_session(name, resume=(conversation,), extra=environment, owned=True)
        self.assertNotEqual(busy.wait(timeout=10), 0)
        self.assertIn('занята', busy.stdout.read().decode())
        self.assertIsNone(foreign.poll())
        foreign.terminate()
        foreign.wait(timeout=5)
        self.assertTrue(self.wait_gone(lambda: not subprocess.check_output([*server, 'list-clients'], env=environment)))
        token = 'e' * 32
        process, terminal = self.open_session(name, token, resume=(conversation,), extra=environment, owned=True)
        self.read_until(process, 'подключена'.encode())
        os.write(terminal, b'owned\r')
        self.read_until(process, 'эхо:owned'.encode())
        self.release('f' * 32)
        self.assertIsNone(process.poll())
        self.release(token)
        self.assertTrue(self.wait_gone(lambda: process.poll() is not None), 'реле осталось подключено')
        self.assertEqual(process.wait(timeout=15), 0)

    @unittest.skipUnless(shutil.which('tmux'), 'нужен настоящий tmux')
    def test_real_tmux_create_resume_and_reenter(self):
        """Настоящий tmux: создание, выход, resume и повторный вход в ту же сессию."""
        binary, server, environment = self.real_tmux()
        self.start_guest(tmux=binary, environment=environment)
        host = dict(environment, AGENT_DOCKER_SESSION_ID='dddddddd-4444-4444-8444-444444444444',
                    AGENT_DOCKER_SESSION_TITLE='Аудит')

        def tmux(*arguments):
            return subprocess.run([*server, *arguments], capture_output=True, text=True,
                                  timeout=5, env=environment)

        name = 'claude-0123456789abcdef'
        process, terminal = self.open_session(name, extra=host)
        self.read_until(process, 'агент [--session-id=dddddddd-4444-4444-8444-444444444444 '
                                 '--name=Аудит]'.encode())
        os.write(terminal, b'hello\r')
        self.read_until(process, 'эхо:hello'.encode())
        os.write(terminal, b'\x1d')
        self.assertEqual(process.wait(timeout=15), 0)
        self.assertEqual(tmux('has-session', '-t', '=' + name).returncode, 0)
        self.assertTrue(self.wait_gone(lambda: not tmux('list-clients').stdout.strip()))

        conversation = 'ffffffff-6666-4666-8666-666666666666'
        cwd = self.work / 'projects' / 'again'
        cwd.mkdir(parents=True)
        self.conversation(conversation, str(cwd))
        resume = 'resume-' + conversation
        process, terminal = self.open_session(resume, resume=(conversation, str(cwd)),
                                              extra=environment)
        self.read_until(process, ('агент [--resume %s] в %s' % (conversation, cwd)).encode())
        os.write(terminal, b'\x1d')
        self.assertEqual(process.wait(timeout=15), 0)
        panes = tmux('list-panes', '-t', '=' + resume, '-F', '#{pane_pid}')
        self.register(conversation, int(panes.stdout.split()[0]), resume)

        # Повторный вход: подключение к той же сессии, второго агента нет.
        again, terminal = self.open_session(resume, resume=(conversation, str(cwd)),
                                            extra=environment)
        self.read_until(again, 'подключена'.encode())
        os.write(terminal, b'again\r')
        self.read_until(again, 'эхо:again'.encode())
        os.write(terminal, b'\x1d')
        self.assertEqual(again.wait(timeout=15), 0)
        sessions = tmux('list-sessions', '-F', '#{session_name}').stdout.split()
        self.assertEqual(sorted(sessions), sorted([name, resume]))
        self.assertEqual(len(tmux('list-panes', '-t', '=' + resume).stdout.splitlines()), 1)


if __name__ == '__main__':
    unittest.main()
