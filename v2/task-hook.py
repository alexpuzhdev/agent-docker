#!/usr/bin/python3 -I
"""Хук Claude Code управляемых сессий задач Atrice: последнее состояние сессии.

Подключается только к сессиям, которые гостевая служба создаёт операцией
task-create (claude --settings=/usr/local/lib/atrice/task-settings.json);
настройки пользователя и обычные сессии не меняются. Claude передаёт событие
JSON-объектом на stdin; хук записывает в /run/atrice/tasks/<session_id>.json
одно состояние:

  SessionStart                     -> starting (управляемая сессия запускается
                                      с поручением: свободной она станет после Stop)
  Stop                             -> idle   (ждёт ввода)
  UserPromptSubmit                 -> busy   (идёт ход; task — tsk_… из ссылки)
  Notification agent_needs_input,
    permission_prompt,
    elicitation_dialog             -> needs_input (ждёт человека)
  Notification idle_prompt         -> idle
  SessionEnd                       -> ended

Задача (task) переживает события без промпта: Stop, Notification,
SessionStart и SessionEnd оставляют task прежнего состояния, иначе хост не
отличил бы «ход по этой задаче закончился без отчёта» от «сессия свободна» и
не смог бы отменить задачу на запросе разрешения. Задачу задаёт только
промпт: ссылка tsk_… — эта задача; промпт без ссылки (человек в сессии) —
ход не по задаче, task снимается (foreign), и отмена задачи не прервёт
Escape-ом ход человека. Чтение прежнего состояния и запись нового — под
блокировкой .lock каталога, той же, что у гостевой службы, поэтому
одновременные события не теряют task.

Гостевая служба при доставке сама записывает сюда busy с task_id поручения и
pending: до первого события хука сессия не выглядит свободной, и второе
поручение в это окно не вставляется. Пока pending, запоздавшие Stop и
Notification idle_prompt прежнего хода состояние не меняют: они относятся не
к доставляемой задаче. UserPromptSubmit снимает pending.

После Escape хук Stop не приходит (проверено taskd.claude_probe на Claude Code
2.1.326), поэтому прерванную сессию хост помечает сам. Текст промпта и ответа
не сохраняется: только имя события, время и task_id из ссылки на поручение.
Хук ничего не печатает и всегда завершается с кодом 0: он не должен влиять на
ход Claude.
"""

import fcntl
import json
import os
import re
import sys
import time

STATE = os.environ.get('AGENT_DOCKER_TASK_STATE', '/run/atrice/tasks')
SESSION = re.compile(r'^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$')
TASK = re.compile(r'tsk_[0-9A-HJKMNP-TV-Z]{26}')
STATES = {'SessionStart': 'starting', 'Stop': 'idle', 'UserPromptSubmit': 'busy', 'SessionEnd': 'ended'}
WAITING = {'agent_needs_input', 'permission_prompt', 'elicitation_dialog'}


class TaskHook:
    """Одно событие хука: разбор, новое состояние по прежнему и атомарная запись."""

    @staticmethod
    def state_of(payload):
        event = payload.get('hook_event_name')
        if event == 'Notification':
            kind = payload.get('notification_type')
            if kind in WAITING:
                return 'needs_input'
            return 'idle' if kind == 'idle_prompt' else None
        return STATES.get(event)

    @staticmethod
    def previous_state(directory, name):
        """Прежнее состояние сессии или {}: только обычный файл, без ссылок."""
        try:
            descriptor = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC, dir_fd=directory)
        except OSError:
            return {}
        try:
            value = json.loads(os.read(descriptor, 4096).decode('utf-8'))
        except (OSError, ValueError, UnicodeDecodeError):
            return {}
        finally:
            os.close(descriptor)
        return value if isinstance(value, dict) else {}

    @staticmethod
    def next_entry(payload, previous):
        """Новое состояние по событию и прежнему; None — не менять."""
        state = TaskHook.state_of(payload)
        if state is None:
            return None
        event = payload['hook_event_name']
        task = previous.get('task') if isinstance(previous.get('task'), str) and \
            TASK.fullmatch(previous['task']) else None
        if previous.get('pending') and (event == 'Stop' or (event == 'Notification' and state == 'idle')):
            # Ссылка на поручение уже уходит: это хвост прежнего хода.
            return None
        entry = {'state': state, 'event': event, 'at': round(time.time(), 3)}
        if event == 'UserPromptSubmit':
            found = TASK.search(str(payload.get('prompt', '')))
            task = found.group(0) if found else None
            if not found:
                entry['foreign'] = True
        elif event == 'Notification':
            entry['notification'] = str(payload.get('notification_type'))[:40]
        if task:
            entry['task'] = task
        if previous.get('pending') and event != 'UserPromptSubmit':
            entry['pending'] = True
        return entry

    @staticmethod
    def record(source):
        """Событие из source (JSON Claude) — в STATE/<session_id>.json; всегда 0."""
        try:
            payload = json.loads(source.read(1 << 20))
        except (ValueError, UnicodeDecodeError, OSError):
            return 0
        if not isinstance(payload, dict) or not SESSION.fullmatch(str(payload.get('session_id', ''))):
            return 0
        if TaskHook.state_of(payload) is None:
            return 0
        name = payload['session_id'] + '.json'
        try:
            directory = os.open(STATE, os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC)
        except OSError:
            return 0
        lock = None
        temporary = '.%s.%d' % (name, os.getpid())
        try:
            lock = os.open('.lock', os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_CLOEXEC, 0o660, dir_fd=directory)
            fcntl.flock(lock, fcntl.LOCK_EX)
            entry = TaskHook.next_entry(payload, TaskHook.previous_state(directory, name))
            if entry is not None:
                descriptor = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_NOFOLLOW | os.O_CLOEXEC,
                                     0o640, dir_fd=directory)
                with os.fdopen(descriptor, 'w') as handle:
                    json.dump(entry, handle)
                os.rename(temporary, name, src_dir_fd=directory, dst_dir_fd=directory)
        except OSError:
            pass
        finally:
            if lock is not None:
                os.close(lock)
            os.close(directory)
        return 0


if __name__ == '__main__':
    sys.exit(TaskHook.record(sys.stdin))
