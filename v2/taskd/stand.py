"""Стенд сервиса задач: настоящая гостевая служба, настоящий tmux, подставной claude.

Ничего не трогает за пределами своего временного каталога:
  * свой сервер tmux на своём сокете;
  * гостевая служба v2/session-responder.py загружается в этот процесс с
    путями стенда и обслуживает один конец socketpair — как порт virtio;
  * вместо Claude — taskd.stand_worker (через PATH сервера tmux стенда), хуки
    — настоящий v2/task-hook.py;
  * модель — подставной LiteLLM пилота со сценарием TaskPlanner;
  * подтверждения — сценарный оператор, вызывающий те же операции, что CLI.

    python3 -m taskd.stand demo    # полный сценарий, итог — JSON
"""

import argparse
import importlib.util
import json
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path

from pilot.chat_providers import LiteLLMChatProvider
from pilot.fake_litellm import FakeLiteLLM
from pilot.litellm_client import ApiKey, LiteLLMEndpoint
from pilot.orchestrator import OrchestratorLoop

from . import contract
from .dispatcher import Dispatcher
from .guest import GuestExecutor, GuestProtocol, SocketStream
from .loop import ServiceGateway
from .planner import TaskPlanner  # noqa: F401 — имя taskd.stand.TaskPlanner сохраняется
from .policy import Principals
from .service import TaskService
from .store import TaskStore

V2 = Path(__file__).resolve().parent.parent
RESPONDER = V2 / 'session-responder.py'
HOOK = V2 / 'task-hook.py'


class StandStream(SocketStream):
    """Постоянный поток к гостевой службе стенда с внедрением сбоев.

    busy_port   — ничего не доходит до гостя (порт занят входом): нет pong;
    drop_reply  — запрос доходит и исполняется, ответ теряется (ChannelLost).
    """

    def __init__(self, sock, guest):
        super().__init__(sock)
        self.guest = guest
        self.after_request = False

    def write(self, data):
        if self.guest.busy_port:
            return
        super().write(data)
        if b'"op": "ping"' not in data:
            self.after_request = True

    def read(self, timeout):
        if self.guest.busy_port:
            time.sleep(min(timeout, 0.2))
            return None
        if self.after_request and self.guest.drop_reply:
            self.guest.drop_reply -= 1
            self.after_request = False
            return b''
        return super().read(timeout)

    def close(self):
        self.after_request = False


class StandGuest:
    def __init__(self, root, ping_timeout=1.0, reply_timeout=10.0):
        self.root = Path(root)
        self.busy_port = False
        self.drop_reply = 0
        self.home = self.root / 'home'
        self.project = self.home / 'atrice'
        self.spool = self.root / 'spool'
        self.state = self.root / 'state'
        self.bin = self.root / 'bin'
        # Реестр Claude Code стенда: подставной claude пишет в него запись о себе,
        # как настоящий (sessions/<pid>.json с sessionId, pid, procStart).
        self.claude_dir = self.root / 'claude-config'
        self.registry = self.claude_dir / 'sessions'
        self.socket_path = str(self.root / 'tmux.sock')
        for folder in (self.project, self.spool, self.state, self.bin, self.registry):
            folder.mkdir(parents=True, exist_ok=True)
        claude = self.bin / 'claude'
        claude.write_text('#!/bin/sh\nexec %s -I %s "$@"\n' % (sys.executable, V2 / 'taskd' / 'stand_worker.py'))
        claude.chmod(0o755)
        self.settings = self.root / 'task-settings.json'
        command = 'AGENT_DOCKER_TASK_STATE=%s %s -I %s' % (self.state, sys.executable, HOOK)
        events = ('SessionStart', 'UserPromptSubmit', 'Stop', 'Notification', 'SessionEnd')
        self.settings.write_text(json.dumps({'hooks': {event: [{'hooks': [{'type': 'command', 'command': command}]}]
                                                       for event in events}}))
        self.environment = {'PATH': '%s:%s' % (self.bin, os.environ.get('PATH', '/usr/bin:/bin')),
                            'HOME': str(self.home), 'TERM': 'xterm-256color', 'LANG': 'C.UTF-8',
                            'ATRICE_STAND_REGISTRY': str(self.registry)}
        subprocess.run(['tmux', '-S', self.socket_path, 'start-server', ';', 'set-option', '-s', 'exit-empty', 'off'],
                       env=self.environment, check=True, timeout=10)
        self.responder = self.load_responder()
        self.host_end, guest_end = socket.socketpair()
        self.guest_end = guest_end
        self.stopped = threading.Event()
        self.thread = threading.Thread(target=self.serve, daemon=True)
        self.thread.start()
        self.protocol = GuestProtocol(lambda: StandStream(self.host_end, self), ping_timeout, reply_timeout)
        self.executor = GuestExecutor(self.protocol)

    def load_responder(self):
        overrides = {'AGENT_DOCKER_TMUX_SOCKET_PATH': self.socket_path, 'AGENT_DOCKER_TASK_ROOT': str(self.spool),
                     'AGENT_DOCKER_TASK_STATE': str(self.state), 'AGENT_DOCKER_TASK_SETTINGS': str(self.settings),
                     'AGENT_DOCKER_TASK_HOME': str(self.home), 'AGENT_DOCKER_CLAUDE': str(self.bin / 'claude'),
                     'AGENT_DOCKER_CLAUDE_DIR': str(self.claude_dir)}
        saved = {key: os.environ.get(key) for key in overrides}
        os.environ.update(overrides)
        try:
            name = 'stand_responder_%d' % id(self)
            spec = importlib.util.spec_from_file_location(name, RESPONDER)
            module = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(module)
        finally:
            for key, value in saved.items():
                if value is None:
                    os.environ.pop(key, None)
                else:
                    os.environ[key] = value
        # Окружение команд tmux службы — окружение стенда (PATH с подставным claude).
        module.tmux_environment = lambda: dict(self.environment, ATRICE_TMUX_SOCKET=self.socket_path)
        return module

    def serve(self):
        port = self.responder.Port(self.guest_end.fileno())
        while not self.stopped.is_set():
            try:
                self.responder.serve(port)
            except self.responder.Gone:
                if self.stopped.is_set():
                    return
                port.buffer = b''
            except OSError:
                return

    def tmux(self, *arguments):
        return subprocess.run(['tmux', '-S', self.socket_path, *arguments], capture_output=True, text=True,
                              timeout=10, env=self.environment)

    def screen(self, name):
        return self.tmux('capture-pane', '-p', '-t', '=%s:' % name).stdout

    def send_keys(self, name, *keys):
        return self.tmux('send-keys', '-t', '=%s:' % name, *keys)

    def kill_session(self, name):
        return self.tmux('kill-session', '-t', '=' + name)

    def sessions(self):
        result = self.tmux('list-sessions', '-F', '#{session_name}')
        return set(result.stdout.split()) if result.returncode == 0 else set()

    def close(self):
        self.stopped.set()
        self.tmux('kill-server')
        for end in (self.host_end, self.guest_end):
            try:
                end.close()
            except OSError:
                pass
        self.thread.join(2)


class Stand:
    """Сервис, исполнитель и гость стенда в одном временном каталоге."""

    PRINCIPAL = 'qwen-host'

    def __init__(self, root=None, max_sessions=2, max_revisions=1, keep=False):
        self.keep = keep
        self.root = Path(root or tempfile.mkdtemp(prefix='atrice-taskd-stand-'))
        self.guest = StandGuest(self.root / 'guest')
        self.principals = Principals({'principals': {
            self.PRINCIPAL: {'vms': {'vm-07': {'projects': {'atrice': str(self.guest.project)},
                                               'max_sessions': max_sessions}},
                             'max_revisions': max_revisions},
            'other-host': {'vms': {'vm-08': {'projects': {'atrice': '/home/agent/atrice'}}}}}})
        self.store_path = self.root / 'host' / 'tasks.db'
        self.store = TaskStore(self.store_path)
        self.service = TaskService(self.store, self.principals)
        self.dispatcher = self.new_dispatcher()

    def new_dispatcher(self, **options):
        options.setdefault('not_after_seconds', 5)
        options.setdefault('reconcile_margin', 1)
        options.setdefault('refresh_seconds', 0)
        return Dispatcher(self.store, self.principals, self.guest.executor, contract.ReportValidator(),
                          spool=str(self.guest.spool), **options)

    def restart_service(self):
        """Как после рестарта хостового процесса: новые объекты над той же базой."""
        self.store = TaskStore(self.store_path)
        self.service = TaskService(self.store, self.principals)
        self.dispatcher = self.new_dispatcher()

    def call(self, name, **arguments):
        return self.service.call(self.PRINCIPAL, name, arguments)

    def wait_state(self, task_id, states, seconds=20, step=True):
        states = (states,) if isinstance(states, str) else states
        deadline = time.monotonic() + seconds
        while time.monotonic() < deadline:
            if step:
                self.dispatcher.step()
            task = self.store.task(task_id)
            if task['state'] in states:
                return task
            time.sleep(0.2)
        raise AssertionError('задача %s: ждали %s, а она %s (%s)' % (
            task_id, states, task['state'], task['attention'] or task['reason']))

    def close(self):
        self.guest.close()
        if not self.keep:
            shutil.rmtree(self.root, ignore_errors=True)


# Сценарий модели для подставного LiteLLM ----------------------------------------

class ScriptedOperator:
    """Оператор стенда: подтверждает каждое назначение теми же операциями, что CLI."""

    def __init__(self, service, name='operator'):
        self.service = service
        self.name = name
        self.approved = []
        self.stop = threading.Event()
        self.thread = threading.Thread(target=self.run, daemon=True)

    def run(self):
        while not self.stop.is_set():
            for item in self.service.pending():
                if item['state'] == 'awaiting_approval':
                    self.service.approve(self.name, item['task_id'])
                    self.approved.append(item['task_id'])
            self.stop.wait(0.2)


class StandCommand:
    """Сценарий стенда и его командная строка."""

    @staticmethod
    def demo(keep=False, mode='tools'):
        """Полный цикл: подставной Qwen через LiteLLM, оператор, исполнитель, гость."""

        stand = Stand(keep=keep)
        secret = 'sk-stand-' + os.urandom(8).hex()
        fake = FakeLiteLLM(api_key=secret, mode=mode).start()
        fake.planner = TaskPlanner()
        operator = ScriptedOperator(stand.service)
        stop = threading.Event()
        worker = threading.Thread(target=stand.dispatcher.run, args=(stop, 0.2), daemon=True)
        try:
            worker.start()
            operator.thread.start()
            # Первая сессия занята длинной задачей: модель должна выбрать не её, а создать вторую.
            busy = stand.call('start_task', request_id='stand-long-task', vm='vm-07', project='atrice',
                              label='audit-a', instructions='[stand:slow=120] Длинная проверка всего репозитория')
            stand.wait_state(busy['task_id'], 'running', step=False)
            endpoint = LiteLLMEndpoint(fake.url(prefix='/litellm/v1'), ApiKey(secret),
                                       allow_loopback_http=True)
            provider = LiteLLMChatProvider(endpoint, 'corp-coder-large')
            loop = OrchestratorLoop(provider, ServiceGateway(stand.service, Stand.PRINCIPAL), mode=mode if mode in (
                'tools', 'schema') else 'auto', max_turns=40, contract=contract.TaskContract.build())
            report = loop.run('Проверь обработку ошибок в cli/orchestratorcheck.go',
                              'Исправь первое замечание из отчёта')
            # Оператор отменяет длинную задачу: Escape в её сессию, сессия прервана.
            stand.service.cancel('operator', busy['task_id'])
            stand.wait_state(busy['task_id'], 'cancelled', step=False)
            tasks = stand.store.task_overview(busy['task_id'])
            summary = {
                'final': report.final, 'stopped': report.stopped, 'mode': report.mode,
                'calls': [call['tool'] + (' ' + call['error'] if call.get('error') else '') for call in report.calls],
                'tasks': tasks, 'approved_by_operator': operator.approved,
                'sessions': stand.store.session_labels(),
                'long_task': stand.store.task(busy['task_id'])['state'],
                'audit_ok': stand.store.verify_audit(), 'audit_records': len(stand.store.audit_records()),
                'secret_in_audit': secret in json.dumps(stand.store.audit_records(), ensure_ascii=False),
            }
            summary['ok'] = bool(report.final and not report.stopped and len(tasks) == 2
                                 and all(task['state'] == 'completed' for task in tasks)
                                 and tasks[1]['revision_of'] == tasks[0]['task_id']
                                 and tasks[0]['session_id'] == tasks[1]['session_id']
                                 and len(operator.approved) == 3 and summary['audit_ok']
                                 and summary['long_task'] == 'cancelled'
                                 and [row['status'] for row in summary['sessions']] == ['interrupted', 'live']
                                 and tasks[0]['session_id'] == summary['sessions'][1]['session_id']
                                 and not summary['secret_in_audit'])
            return summary
        finally:
            stop.set()
            operator.stop.set()
            worker.join(5)
            fake.stop()
            stand.close()

    @staticmethod
    def run(argv=None):
        parser = argparse.ArgumentParser(description='Стенд сервиса задач Atrice')
        parser.add_argument('command', choices=('demo',))
        parser.add_argument('--mode', default='tools', choices=('tools', 'schema', 'no-tools'))
        parser.add_argument('--keep', action='store_true')
        arguments = parser.parse_args(argv)
        summary = StandCommand.demo(arguments.keep, arguments.mode)
        print(json.dumps(summary, ensure_ascii=False, indent=2))
        return 0 if summary['ok'] else 1


# Прежнее имя сценария (его импортируют тесты).
demo = StandCommand.demo


if __name__ == '__main__':
    sys.exit(StandCommand.run())
