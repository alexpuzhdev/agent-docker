"""Проверка флагов и событий хуков установленного Claude Code.

Запускается в отдельной тестовой сессии и ничего не трогает в рабочих:
  * свой сервер tmux (отдельный сокет во временном каталоге);
  * свой каталог настроек Claude (CLAUDE_CONFIG_DIR во временном каталоге),
    поэтому ни ~/.claude, ни настройки рабочих сессий не читаются и не пишутся;
  * вместо модели — подставной Messages API на 127.0.0.1 (ANTHROPIC_BASE_URL,
    фиктивный ключ), внешний трафик закрыт прокси на мёртвый порт.

Что проверяется — ровно то, на что опирается доставка поручений:
  flags  — в claude --help есть --session-id, --name, --settings;
  hooks  — интерактивная сессия, запущенная как управляемая
           (new-session -d … claude --session-id --name --settings "<ссылка>"),
           сама начинает ход по позиционному промпту; хуки UserPromptSubmit,
           Stop, Notification и SessionStart приходят с session_id, равным
           --session-id; вставка через tmux load-buffer/paste-buffer -p и Enter
           начинает следующий ход; Escape во время хода его прерывает;
           реестр Claude (CLAUDE_CONFIG_DIR/sessions) называет живой процесс
           разговора, этот процесс — потомок процесса панели и стоит на
           переднем плане её терминала (idle, во время хода и на запросе
           разрешения): на это опирается проверка владельца перед вводом.

Вывод — одна строка JSON: найденные флаги, события по порядку (только имена
событий и имена полей, без содержимого) и итог по каждому пункту.

    python3 -m taskd.claude_probe flags
    python3 -m taskd.claude_probe hooks [--claude claude] [--keep]
"""

import argparse
import json
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

REQUIRED_FLAGS = ('--session-id', '--name', '--settings')
HOOK_EVENTS = ('SessionStart', 'UserPromptSubmit', 'Stop', 'Notification', 'SessionEnd')
FAKE_KEY = 'sk-ant-probe-not-a-real-key-000000000000'


class ProcessTable:
    """Поля /proc/<pid>/stat процессов Claude и панели."""

    @staticmethod
    def stat(pid):
        """Поля /proc/<pid>/stat после имени процесса: [0] состояние, [1] ppid, [2] pgrp,
        [4] tty_nr, [5] tpgid, [19] время запуска; None — процесса нет."""
        try:
            with open('/proc/%d/stat' % pid, 'rb') as handle:
                return handle.read().rsplit(b')', 1)[1].decode('ascii', 'replace').split()
        except (OSError, IndexError):
            return None


class ProbeCommand:
    """Командная строка проверки: flags или hooks."""

    @staticmethod
    def run(argv=None):
        parser = argparse.ArgumentParser(description=__doc__.split('\n')[0])
        parser.add_argument('check', choices=('flags', 'hooks'))
        parser.add_argument('--claude', default='claude')
        parser.add_argument('--keep', action='store_true', help='не удалять временный каталог')
        arguments = parser.parse_args(argv)
        try:
            report = FlagReport(arguments.claude).collect() if arguments.check == 'flags' else \
                HookProbe(arguments.claude, arguments.keep).run()
        except ProbeFailure as failure:
            print(json.dumps({'ok': False, 'error': str(failure)}, ensure_ascii=False))
            return 1
        print(json.dumps(report, ensure_ascii=False))
        return 0 if report['ok'] else 1


class ProbeFailure(Exception):
    pass


class FlagReport:
    """Какие нужные флаги объявлены в claude --help."""

    def __init__(self, claude):
        self.claude = claude

    def collect(self):
        completed = subprocess.run([self.claude, '--help'], capture_output=True, text=True, timeout=60,
                                   env=dict(os.environ, DISABLE_AUTOUPDATER='1'))
        text = completed.stdout + completed.stderr
        version = subprocess.run([self.claude, '--version'], capture_output=True, text=True,
                                 timeout=60).stdout.strip()
        found = {flag: (flag + ' ') in text or (flag + ',') in text or (flag + '=') in text
                 for flag in REQUIRED_FLAGS}
        return {'version': version, 'flags': found, 'ok': all(found.values())}


class FakeMessagesApi:
    """Подставной Anthropic Messages API: на каждый запрос — короткий ответ.

    stall — следующий потоковый ответ держится открытым, пока его не
    отпустят (нужно для проверки Escape во время хода).
    """

    def __init__(self):
        self.requests = []
        self.stall = threading.Event()
        self.release = threading.Event()
        api = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *arguments):
                pass

            def do_GET(self):
                api.requests.append(('GET', self.path.split('?')[0]))
                self.send_response(404)
                self.send_header('Content-Length', '0')
                self.end_headers()

            def do_HEAD(self):
                self.do_GET()

            def do_POST(self):
                length = int(self.headers.get('Content-Length') or 0)
                body = json.loads(self.rfile.read(length) or b'{}')
                api.requests.append(('POST', self.path.split('?')[0]))
                if not self.path.startswith('/v1/messages') or 'count_tokens' in self.path:
                    payload = json.dumps({'input_tokens': 10}).encode()
                    self.send_response(200)
                    self.send_header('Content-Type', 'application/json')
                    self.send_header('Content-Length', str(len(payload)))
                    self.end_headers()
                    self.wfile.write(payload)
                    return
                api.answer(self, body)

        self.server = ThreadingHTTPServer(('127.0.0.1', 0), Handler)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)

    @staticmethod
    def last_user_text(body):
        for message in reversed(body.get('messages', [])):
            if message.get('role') != 'user':
                continue
            content = message.get('content')
            if isinstance(content, str):
                return content
            return ' '.join(part.get('text', '') for part in content if isinstance(part, dict))
        return ''

    def answer(self, handler, body):
        model = body.get('model', 'claude-probe')
        if 'tsk_probe4' in self.last_user_text(body) and body.get('stream'):
            return self.ask_permission(handler, model)
        stalled = self.stall.is_set()
        if stalled:
            self.stall.clear()
        if not body.get('stream'):
            payload = json.dumps({
                'id': 'msg_probe', 'type': 'message', 'role': 'assistant', 'model': model,
                'content': [{'type': 'text', 'text': 'probe'}], 'stop_reason': 'end_turn',
                'stop_sequence': None, 'usage': {'input_tokens': 10, 'output_tokens': 1}}).encode()
            handler.send_response(200)
            handler.send_header('Content-Type', 'application/json')
            handler.send_header('Content-Length', str(len(payload)))
            handler.end_headers()
            handler.wfile.write(payload)
            return
        handler.send_response(200)
        handler.send_header('Content-Type', 'text/event-stream')
        handler.end_headers()

        def event(name, data):
            handler.wfile.write(('event: %s\ndata: %s\n\n' % (name, json.dumps(data))).encode())
            handler.wfile.flush()

        try:
            event('message_start', {'type': 'message_start', 'message': {
                'id': 'msg_probe', 'type': 'message', 'role': 'assistant', 'model': model, 'content': [],
                'stop_reason': None, 'stop_sequence': None, 'usage': {'input_tokens': 10, 'output_tokens': 1}}})
            event('content_block_start', {'type': 'content_block_start', 'index': 0,
                                          'content_block': {'type': 'text', 'text': ''}})
            event('content_block_delta', {'type': 'content_block_delta', 'index': 0,
                                          'delta': {'type': 'text_delta', 'text': 'Принято.'}})
            if stalled:
                self.release.wait(30)
            event('content_block_stop', {'type': 'content_block_stop', 'index': 0})
            event('message_delta', {'type': 'message_delta', 'delta': {'stop_reason': 'end_turn',
                                                                       'stop_sequence': None},
                                    'usage': {'output_tokens': 3}})
            event('message_stop', {'type': 'message_stop'})
        except (BrokenPipeError, ConnectionResetError):
            pass

    def ask_permission(self, handler, model):
        """Ответ с вызовом Bash: Claude спросит разрешение, и придёт Notification."""
        handler.send_response(200)
        handler.send_header('Content-Type', 'text/event-stream')
        handler.end_headers()

        def event(name, data):
            handler.wfile.write(('event: %s\ndata: %s\n\n' % (name, json.dumps(data))).encode())
            handler.wfile.flush()

        event('message_start', {'type': 'message_start', 'message': {
            'id': 'msg_probe4', 'type': 'message', 'role': 'assistant', 'model': model, 'content': [],
            'stop_reason': None, 'stop_sequence': None, 'usage': {'input_tokens': 10, 'output_tokens': 1}}})
        event('content_block_start', {'type': 'content_block_start', 'index': 0, 'content_block': {
            'type': 'tool_use', 'id': 'toolu_probe4', 'name': 'Bash', 'input': {}}})
        event('content_block_delta', {'type': 'content_block_delta', 'index': 0, 'delta': {
            'type': 'input_json_delta',
            'partial_json': json.dumps({'command': 'touch /tmp/atrice-probe-never', 'description': 'probe'})}})
        event('content_block_stop', {'type': 'content_block_stop', 'index': 0})
        event('message_delta', {'type': 'message_delta', 'delta': {'stop_reason': 'tool_use',
                                                                   'stop_sequence': None},
                                'usage': {'output_tokens': 5}})
        event('message_stop', {'type': 'message_stop'})

    def start(self):
        self.thread.start()
        return 'http://127.0.0.1:%d' % self.server.server_address[1]

    def stop(self):
        self.release.set()
        self.server.shutdown()


class HookProbe:
    """Управляемая тестовая сессия под своим tmux и своим каталогом настроек."""

    def __init__(self, claude, keep=False):
        self.claude = claude
        self.keep = keep
        self.root = Path(tempfile.mkdtemp(prefix='atrice-claude-probe-'))
        self.events_path = self.root / 'events.jsonl'
        self.socket = str(self.root / 'tmux.sock')
        self.session = 'probe-' + uuid.uuid4().hex[:8]
        # Цель панели — «=имя:»: точное совпадение сессии; «=имя» без двоеточия
        # tmux принимает только как цель сессии, а не панели.
        self.pane = '=' + self.session + ':'
        self.conversation = str(uuid.uuid4())
        self.workdir = self.root / 'work'
        self.config = self.root / 'config'
        self.spool = self.root / 'spool'

    def tmux(self, *arguments, check=True):
        return subprocess.run(['tmux', '-S', self.socket, *arguments], capture_output=True, text=True,
                              check=check, timeout=20)

    def write_settings(self):
        recorder = self.root / 'record_hook.py'
        recorder.write_text(
            'import json, sys\n'
            'payload = json.load(sys.stdin)\n'
            'entry = {"event": payload.get("hook_event_name"), "session_id": payload.get("session_id"),\n'
            '         "fields": sorted(payload), "type": payload.get("notification_type")}\n'
            'with open(%r, "a") as journal:\n'
            '    journal.write(json.dumps(entry) + "\\n")\n' % str(self.events_path))
        command = '%s %s' % (sys.executable, recorder)
        hooks = {event: [{'hooks': [{'type': 'command', 'command': command}]}] for event in HOOK_EVENTS}
        settings = self.root / 'settings.json'
        # Каталог поручений — не через --add-dir: в интерактивном режиме он
        # спрашивает доверие к каталогу и останавливает сессию на диалоге.
        # Доступ даёт permissions.additionalDirectories в том же файле настроек.
        settings.write_text(json.dumps({'hooks': hooks, 'permissions': {
            'additionalDirectories': [str(self.spool)],
            'allow': ['Read(/%s/**)' % self.spool, 'Write(/%s/**)' % self.spool, 'Edit(/%s/**)' % self.spool]}}))
        return settings

    def seed_config(self):
        self.config.mkdir()
        self.spool.mkdir()
        self.workdir.mkdir()
        (self.config / '.claude.json').write_text(json.dumps({
            'hasCompletedOnboarding': True, 'theme': 'dark',
            'customApiKeyResponses': {'approved': [FAKE_KEY[-20:]], 'rejected': []},
            'projects': {str(self.workdir): {'hasTrustDialogAccepted': True,
                                             'hasCompletedProjectOnboarding': True}}}))

    def events(self):
        if not self.events_path.exists():
            return []
        return [json.loads(line) for line in self.events_path.read_text().splitlines() if line.strip()]

    def owner_view(self):
        """Кто владеет панелью: запись реестра Claude, предки процесса, передний план.

        Только факты без содержимого: имена полей записи, форма поля tmux
        (имя сессии заменено на <session>), совпадения pid и терминала.
        """
        view = {'registry': False}
        pane = self.tmux('display-message', '-p', '-t', self.pane, '#{pane_pid} #{pane_tty}',
                         check=False).stdout.split()
        if len(pane) != 2:
            return dict(view, pane=False)
        pane_pid, pane_tty = int(pane[0]), pane[1]
        registry = self.config / 'sessions'
        record = None
        for path in sorted(registry.glob('*.json')) if registry.is_dir() else []:
            try:
                candidate = json.loads(path.read_text())
            except (OSError, ValueError):
                continue
            if isinstance(candidate, dict) and candidate.get('sessionId') == self.conversation:
                record = candidate
        if record is None:
            return view
        pid = record.get('pid')
        place = record.get('tmux')
        view.update(registry=True, fields=sorted(record),
                    tmux=place.replace(self.session, '<session>') if isinstance(place, str) else place)
        stat = ProcessTable.stat(pid) if isinstance(pid, int) else None
        view['alive'] = bool(stat) and str(record.get('procStart')) == stat[19]
        ancestors, current = [], pid
        for _ in range(32):
            ancestors.append(current)
            fields = ProcessTable.stat(current)
            if current == pane_pid or not fields:
                break
            current = int(fields[1])
        view['descends_from_pane'] = pane_pid in ancestors
        try:
            terminal = os.stat(pane_tty).st_rdev
        except OSError:
            terminal = None
        view['foreground'] = bool(stat) and stat[2] == stat[5] and terminal is not None \
            and int(stat[4]) == terminal
        return view

    def wait_for(self, predicate, seconds, what):
        deadline = time.monotonic() + seconds
        while time.monotonic() < deadline:
            if predicate(self.events()):
                return
            time.sleep(0.2)
        screen = self.tmux('capture-pane', '-p', '-t', self.pane, check=False).stdout
        raise ProbeFailure('%s: не дождались за %d с; экран:\n%s' % (what, seconds, screen[-1500:]))

    def run(self):
        api = FakeMessagesApi()
        base = api.start()
        settings = self.write_settings()
        self.seed_config()
        environment = {
            'PATH': os.environ.get('PATH', '/usr/bin:/bin'), 'HOME': str(self.root),
            'TERM': 'xterm-256color', 'LANG': os.environ.get('LANG', 'C.UTF-8'),
            'CLAUDE_CONFIG_DIR': str(self.config), 'ANTHROPIC_BASE_URL': base,
            'ANTHROPIC_API_KEY': FAKE_KEY, 'DISABLE_AUTOUPDATER': '1', 'DISABLE_TELEMETRY': '1',
            'CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC': '1', 'DISABLE_ERROR_REPORTING': '1',
            'HTTPS_PROXY': 'http://127.0.0.1:9', 'HTTP_PROXY': 'http://127.0.0.1:9',
            'NO_PROXY': '127.0.0.1,localhost'}
        pointer = 'Поручение tsk_probe: ответь одним словом.'
        result = {'session_id_requested': self.conversation}
        try:
            command = ['env', '-i'] + ['%s=%s' % item for item in environment.items()] + [
                self.claude, '--session-id=' + self.conversation, '--name=atrice-probe',
                '--settings=' + str(settings), pointer]
            self.tmux('new-session', '-d', '-s', self.session, '-x', '160', '-y', '45',
                      '-c', str(self.workdir), '--', *command)
            self.wait_for(lambda events: any(e['event'] == 'Stop' for e in events), 90,
                          'первый ход по позиционному промпту')
            result['owner_idle'] = self.owner_view()
            result['positional_prompt_starts_turn'] = any(e['event'] == 'UserPromptSubmit'
                                                          for e in self.events())
            # Доставка в простаивающую сессию: вставка и Enter.
            buffer_file = self.root / 'pointer.txt'
            buffer_file.write_text('Поручение tsk_probe2: ещё одно слово.')
            time.sleep(1)
            self.tmux('load-buffer', '-b', 'atrice-probe', str(buffer_file))
            self.tmux('paste-buffer', '-p', '-d', '-b', 'atrice-probe', '-t', self.pane)
            time.sleep(0.5)
            self.tmux('send-keys', '-t', self.pane, 'Enter')
            self.wait_for(lambda events: sum(e['event'] == 'Stop' for e in events) >= 2, 60,
                          'второй ход после вставки')
            result['paste_enter_starts_turn'] = sum(e['event'] == 'UserPromptSubmit'
                                                    for e in self.events()) >= 2
            # Escape во время хода: ответ модели задерживается, Escape его прерывает.
            api.stall.set()
            buffer_file.write_text('Поручение tsk_probe3: долгий ход.')
            self.tmux('load-buffer', '-b', 'atrice-probe', str(buffer_file))
            self.tmux('paste-buffer', '-p', '-d', '-b', 'atrice-probe', '-t', self.pane)
            time.sleep(0.5)
            self.tmux('send-keys', '-t', self.pane, 'Enter')
            self.wait_for(lambda events: sum(e['event'] == 'UserPromptSubmit' for e in events) >= 3, 30,
                          'третий ход')
            time.sleep(2)
            result['owner_busy'] = self.owner_view()
            stops_before = sum(e['event'] == 'Stop' for e in self.events())
            self.tmux('send-keys', '-t', self.pane, 'Escape')
            time.sleep(3)
            api.release.set()
            time.sleep(2)
            screen = self.tmux('capture-pane', '-p', '-t', self.pane, check=False).stdout
            result['escape_interrupts'] = 'Interrupted' in screen or 'interrupted' in screen.lower()
            result['stop_after_escape'] = sum(e['event'] == 'Stop' for e in self.events()) > stops_before
            # Запрос разрешения: модель просит Bash, Claude ждёт ответа человека.
            buffer_file.write_text('Поручение tsk_probe4: выполни команду.')
            self.tmux('load-buffer', '-b', 'atrice-probe', str(buffer_file))
            self.tmux('paste-buffer', '-p', '-d', '-b', 'atrice-probe', '-t', self.pane)
            time.sleep(0.5)
            self.tmux('send-keys', '-t', self.pane, 'Enter')
            try:
                self.wait_for(lambda events: any(e['event'] == 'Notification' for e in events), 30,
                              'Notification при запросе разрешения')
                result['notification_on_permission'] = True
                result['owner_needs_input'] = self.owner_view()
            except ProbeFailure:
                result['notification_on_permission'] = False
            screen = self.tmux('capture-pane', '-p', '-t', self.pane, check=False).stdout
            result['permission_prompt_shown'] = 'Do you want' in screen or 'proceed' in screen.lower()
            result['command_not_run'] = not Path('/tmp/atrice-probe-never').exists()
            self.tmux('send-keys', '-t', self.pane, 'Escape')
            time.sleep(1)
        finally:
            self.tmux('kill-server', check=False)
            api.stop()
        events = self.events()
        result['events'] = [{'event': e['event'], 'fields': e['fields'],
                             **({'type': e['type']} if e.get('type') else {})} for e in events]
        result['session_id_matches'] = bool(events) and all(
            e['session_id'] == self.conversation for e in events)
        result['seen'] = sorted({e['event'] for e in events})
        result['api_requests'] = sorted({'%s %s' % request for request in api.requests})
        if not self.keep:
            shutil.rmtree(self.root, ignore_errors=True)
        else:
            result['kept'] = str(self.root)
        result['owner_confirmed'] = all(
            (result.get(key) or {}).get(check)
            for key in ('owner_idle', 'owner_busy') for check in ('registry', 'alive', 'descends_from_pane',
                                                                 'foreground'))
        result['ok'] = bool(result.get('positional_prompt_starts_turn') and result.get('paste_enter_starts_turn')
                            and result['session_id_matches'] and result['owner_confirmed']
                            and {'UserPromptSubmit', 'Stop'} <= set(result['seen']))
        return result


if __name__ == '__main__':
    sys.exit(ProbeCommand.run())
