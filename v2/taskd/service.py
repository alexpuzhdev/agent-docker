"""Сервис задач: решения о назначениях живут здесь, а не в модели.

Три стороны работают через этот модуль и не знают друг о друге:

  модель    — list_sessions, start_task, get_task (через шлюз инструментов);
  оператор  — pending, show, approve, reject, cancel, resolve (taskd.operator_cli);
  исполнение — берёт подтверждённое и доставляет в гостя (taskd.dispatcher).

Модель только предлагает. Сервис проверяет права (ВМ, проект, принципал),
занятость сессии, лимит доработок, идемпотентность по request_id
и не пропускает в поручение адрес и учётные данные модели. Ни одно
назначение не уходит в гостя без approve оператора — и доработка тоже.

Состояния задачи:

  awaiting_approval -> approved -> dispatching -> running -> completed
         | reject          | cancel      |  cancel   |
         v                 v             v           v
      rejected         cancelled     cancelling -> cancelled
  dispatching: доставка не подтверждена -> needs_attention (оператор)
  running: срок -> timed_out; сессия пропала -> needs_attention
  needs_attention: resolve fail -> failed; cancel -> cancelling
"""

import hashlib
import json
import sqlite3
import time
from collections.abc import Callable
from typing import Any

from pilot.contract import SchemaViolation
from pilot.service import SensitiveText

from . import contract
from .policy import Grant
from .protocols import GrantReader
from .store import Conflict, TaskStore

ACTIVE = ('awaiting_approval', 'approved', 'dispatching', 'running', 'cancelling', 'needs_attention')
FINAL = ('completed', 'failed', 'rejected', 'cancelled', 'timed_out')
LIVE_SESSION = ('reserved', 'live', 'interrupted')
POLL_SECONDS = 0.5


class Refusal(Exception):
    def __init__(self, code, message):
        super().__init__(message)
        self.code = code
        self.message = message

    def result(self):
        return {'ok': False, 'error': self.code, 'message': self.message}


class ContentDigest:
    """sha256 значений для аудита и ключей повтора: тексты в аудит не попадают."""

    @staticmethod
    def of(value):
        if not isinstance(value, (bytes, str)):
            value = json.dumps(value, ensure_ascii=False, sort_keys=True)
        if isinstance(value, str):
            value = value.encode('utf-8')
        return hashlib.sha256(value).hexdigest()


class TaskService:
    def __init__(self, store: TaskStore, principals: GrantReader,
                 sensitive: SensitiveText | None = None, clock: Callable[[], float] = time.time,
                 sleep: Callable[[float], None] = time.sleep, *,
                 refresh_sessions: Callable[[str], bool] | None = None,
                 catalog_factory: Callable[[dict[str, Any]], contract.ToolCatalog] = contract.ToolCatalog) -> None:
        self.store = store
        self.refresh_sessions = refresh_sessions
        self.submit_catalog = catalog_factory(contract.SUBMIT_SCHEMAS)
        self.principals = principals
        self.sensitive = sensitive or SensitiveText([])
        self.clock = clock
        self.sleep = sleep

    # Модель ---------------------------------------------------------------

    def call(self, principal, name, arguments):
        """Вход шлюза инструментов: схема, затем операция; отказ — результатом."""
        try:
            contract.TaskContract.check_call(name, arguments)
            if name == 'list_sessions':
                return self.list_sessions(principal, arguments.get('vm'))
            if name == 'start_task':
                return self.start_task(principal, arguments)
            if name == 'get_task':
                return self.get_task(principal, arguments['task_id'], arguments.get('wait_seconds', 0))
            raise Refusal('unknown-tool', 'неизвестный инструмент')
        except SchemaViolation as violation:
            return {'ok': False, 'error': 'bad-arguments', 'message': str(violation)}
        except Refusal as refusal:
            return self.audit_refusal(principal, name, arguments, refusal)

    def submit_task(self, principal: str, arguments: dict[str, Any]) -> dict[str, Any]:
        """Назначить задачу через хостовый API с автоматическим выбором сессии."""
        try:
            self.submit_catalog.check_call('submit_task', arguments)
            return self._register(principal, arguments, 'submit_task')
        except SchemaViolation as violation:
            return {'ok': False, 'error': 'bad-arguments', 'message': str(violation)}
        except Refusal as refusal:
            return self.audit_refusal(principal, 'submit_task', arguments, refusal)

    submit = submit_task

    def audit_refusal(self, principal: str, name: str, arguments: dict[str, Any], refusal: Refusal) -> dict[str, Any]:
        with self.store.transaction() as connection:
            self.store.audit(connection, principal, name, self.audit_detail(name, arguments),
                             {'refused': refusal.code})
        return refusal.result()

    @staticmethod
    def audit_detail(name, arguments):
        detail = {key: value for key, value in arguments.items() if key != 'instructions'}
        if 'instructions' in arguments:
            detail['instructions_sha256'] = ContentDigest.of(arguments['instructions'])
            detail['instructions_chars'] = len(arguments['instructions'])
        return detail

    def grant(self, principal):
        grant = self.principals.grant(principal)
        if grant is None:
            raise Refusal('forbidden', 'принципалу ничего не разрешено')
        return grant

    def list_sessions(self, principal, vm=None):
        grant = self.grant(principal)
        if vm is not None and grant.vm(vm) is None:
            raise Refusal('forbidden', 'эта ВМ не разрешена')
        vms = [vm] if vm else sorted(grant.vms)
        unavailable = {name for name in vms if self.refresh_sessions and not self.refresh_sessions(name)}
        sessions, places = [], []
        with self.store.reading() as connection:
            for name in vms:
                vm_grant = grant.vm(name)
                rows = self.own_sessions(principal, name, connection)
                rows = [row for row in rows if row['project'] in vm_grant.projects]
                for row in rows:
                    if name in unavailable:
                        row['hook_state'] = None
                    sessions.append(self.session_view(row, connection))
                places.append({'vm': name, 'projects': sorted(vm_grant.projects)})
        with self.store.transaction() as connection:
            self.store.audit(connection, principal, 'list_sessions', {'vm': vm}, {'count': len(sessions)})
        return {'ok': True, 'sessions': sessions, 'vms': places}

    def session_view(self, row, connection):
        active = self.store.active_task(row['session_id'], ACTIVE, connection, latest=True)
        if active:
            state = 'busy'
        elif row['status'] == 'reserved':
            state = 'creating'
        elif row['status'] == 'interrupted':
            state = 'interrupted'
        else:
            state = row['hook_state'] or 'unknown'
        view = {'session_id': row['session_id'], 'label': row['label'], 'project': row['project'],
                'vm': row['vm'], 'state': state, 'active_task': active['task_id'] if active else None}
        if row['checked_at']:
            view['checked_seconds_ago'] = int(max(self.clock() - row['checked_at'], 0))
        return view

    def start_task(self, principal: str, arguments: dict[str, Any]) -> dict[str, Any]:
        return self._register(principal, arguments, 'start_task')

    def check_instructions(self, instructions: str) -> None:
        conflicts = (
            (not instructions.strip(), 'пустое поручение'),
            (not contract.TextPolicy.acceptable_instructions(instructions),
             'в поручении управляющие или невидимые символы'),
            (self.sensitive.found_in(instructions), 'в поручении адрес или учётные данные модели'),
        )
        for rejected, message in conflicts:
            if rejected:
                raise Refusal('instructions-rejected', message)

    def verify_sessions(self, grant: Grant, arguments: dict[str, Any]) -> None:
        """Опрос до транзакции. Повтор запроса не зависит от доступности ВМ."""
        vm, project = arguments['vm'], arguments['project']
        if self.refresh_sessions is None or grant.project_dir(vm, project) is None:
            return
        if self.store.request(grant.principal, arguments['request_id']):
            return
        existing = self.store.has_project_sessions(grant.principal, vm, project, LIVE_SESSION)
        if existing and not self.refresh_sessions(vm):
            raise Refusal('session-state-unknown', 'Не удалось сверить сессии с ВМ. Повторите запрос.')

    def _register(self, principal: str, arguments: dict[str, Any], operation: str) -> dict[str, Any]:
        grant = self.grant(principal)
        instructions = arguments['instructions']
        self.check_instructions(instructions)
        automatic = operation == 'submit_task'
        if automatic:
            self.verify_sessions(grant, arguments)
        body_sha = ContentDigest.of({'operation': operation, 'arguments': arguments} if automatic else arguments)
        request_id = arguments['request_id']
        with self.store.transaction() as connection:
            known = self.store.request(principal, request_id, connection)
            if known and known['body_sha'] != body_sha:
                raise Refusal('request-conflict', 'этот request_id уже использован для другого назначения')
            if known:
                task = self.store.task(known['task_id'], connection)
                duplicate = True
            else:
                task, duplicate = self._assign(grant, arguments, connection, automatic)
                self.store.add_request(connection, principal, request_id, body_sha, task['task_id'])
            outcome = {'duplicate': task['task_id']} if duplicate else {
                'task_id': task['task_id'], 'session_id': task['session_id'],
                'creates_session': bool(task['creates_session']),
            }
            self.store.audit(connection, principal, operation, self.audit_detail(operation, arguments), outcome)
            return dict(self.task_view(task, connection), ok=True, duplicate=duplicate)

    def _assign(self, grant: Grant, arguments: dict[str, Any],
                connection: sqlite3.Connection, automatic: bool) -> tuple[dict[str, Any], bool]:
        """Вернуть задачу и признак повтора в рамках открытой транзакции."""
        session, creates, revision_of, root_id = self.target(grant, arguments, connection, automatic=automatic)
        principal = grant.principal
        instructions_sha = ContentDigest.of(arguments['instructions'])
        if not automatic:
            same = self.store.same_active_task(principal, session['session_id'], instructions_sha, revision_of,
                                               ACTIVE, connection)
            if same:
                return same, True
        if creates:
            self.store.add_session(connection, session, principal, 'reserved', self.clock())
        task_id = contract.Identifiers.new_task_id(self.clock())
        now = self.clock()
        self.store.add_task(connection, task_id, principal, arguments['request_id'], session['session_id'],
                            creates, revision_of, root_id or task_id, arguments['instructions'], instructions_sha,
                            'awaiting_approval',
                            arguments.get('deadline_minutes', contract.DEFAULT_DEADLINE_MINUTES), now)
        self.store.add_transition(connection, task_id, now, 'awaiting_approval', principal, None)
        return self.store.task(task_id, connection), False

    def target(self, grant: Grant, arguments: dict[str, Any], connection: sqlite3.Connection,
               *, automatic: bool = False) -> tuple[dict[str, Any], bool, str | None, str | None]:
        """Сессия назначения: (сессия, создаётся ли, revision_of, root_id)."""
        revision_of = arguments.get('revision_of')
        existing = arguments.get('session_id')
        new_fields = [name for name in ('vm', 'project', 'label') if name in arguments]
        if 'label' in arguments and not contract.LABEL.fullmatch(arguments['label']):
            # fullmatch: «$» схемы пропустил бы перевод строки в конце.
            raise Refusal('bad-arguments', 'label не подходит')
        if revision_of:
            if existing or new_fields:
                raise Refusal('bad-target', 'доработка идёт в ту же сессию: session_id, vm, project, label не нужны')
            parent = self.store.task(revision_of, connection)
            if not parent or parent['principal'] != grant.principal:
                raise Refusal('unknown-task', 'такой задачи нет')
            if parent['state'] != 'completed':
                raise Refusal('revision-not-allowed', 'дорабатывать можно только завершённую задачу')
            count = self.store.revision_count(parent['root_id'], connection)
            if count >= grant.max_revisions:
                raise Refusal('revision-limit', 'лимит доработок по этой задаче исчерпан')
            session = self.usable_session(grant, parent['session_id'], connection)
            return session, False, revision_of, parent['root_id']
        if existing:
            if new_fields:
                raise Refusal('bad-target', 'укажите либо session_id, либо vm + project + label')
            return self.usable_session(grant, existing, connection), False, None, None
        if 'vm' not in arguments or 'label' not in arguments:
            raise Refusal('bad-target', 'для новой сессии нужны vm и label (и project, если в ВМ их несколько)')
        vm, label = arguments['vm'], arguments['label']
        vm_grant = grant.vm(vm)
        if vm_grant is None or not vm_grant.projects:
            raise Refusal('forbidden', 'в этой ВМ нет разрешённых проектов')
        project = arguments.get('project')
        if project is None:
            # Проект можно не называть, только если выбор единственный.
            if len(vm_grant.projects) != 1:
                raise Refusal('project-required', 'в этой ВМ разрешено несколько проектов: укажите project '
                              '(%s)' % ', '.join(sorted(vm_grant.projects)))
            project = next(iter(vm_grant.projects))
        if project not in vm_grant.projects:
            raise Refusal('forbidden', 'этот проект в этой ВМ не разрешён')
        if automatic:
            session = self.store.free_session(connection, grant.principal, vm, project, label, ACTIVE)
            if session:
                return session, False, None, None
        rows = self.own_sessions(grant.principal, vm, connection)
        if any(row['label'] == label for row in rows):
            raise Refusal('label-taken', 'сессия с таким label уже есть')
        name = contract.Identifiers.new_session_name()
        return ({'session_id': '%s:%s' % (vm, name), 'vm': vm, 'name': name, 'label': label, 'project': project,
                 'conversation': contract.Identifiers.new_conversation_id()}, True, None, None)

    def own_sessions(self, principal, vm, connection):
        """Управляемые сессии принципала в ВМ."""
        return self.store.principal_sessions(principal, vm, LIVE_SESSION, connection)

    def usable_session(self, grant, session_id, connection):
        session = self.store.session(session_id, connection)
        if not session or session['principal'] != grant.principal or \
                grant.project_dir(session['vm'], session['project']) is None:
            raise Refusal('unknown-session', 'такой управляемой сессии нет')
        if session['status'] == 'interrupted':
            raise Refusal('session-state-unknown', 'сессия прервана отменой: состояние неизвестно, нужна новая')
        if session['status'] != 'live':
            raise Refusal('session-gone' if session['status'] == 'gone' else 'session-busy',
                          'сессия недоступна (%s)' % session['status'])
        active = self.store.active_task(session_id, ACTIVE, connection)
        if active:
            raise Refusal('session-busy', 'в сессии идёт задача %s' % active['task_id'])
        if session['hook_state'] != 'idle':
            raise Refusal('session-busy' if session['hook_state'] in ('busy', 'needs_input') else
                          'session-state-unknown', 'сессия не свободна по её хукам (%s)' % session['hook_state'])
        return session

    def get_task(self, principal, task_id, wait_seconds=0):
        self.grant(principal)
        task = self.store.task(task_id)
        if not task or task['principal'] != principal:
            raise Refusal('unknown-task', 'такой задачи нет')
        deadline = self.clock() + min(max(wait_seconds, 0), contract.WAIT_MAX)
        state, updated = task['state'], task['updated']
        while self.clock() < deadline and task['state'] not in FINAL + ('needs_attention',):
            self.sleep(POLL_SECONDS)
            task = self.store.task(task_id)
            if task['state'] != state or (task['updated'] != updated and task['attention']):
                break
        with self.store.reading() as connection:
            return dict(self.task_view(task, connection), ok=True)

    def task_view(self, task, connection):
        session = self.store.session(task['session_id'], connection)
        view = {'task_id': task['task_id'], 'state': task['state'], 'session_id': task['session_id'],
                'label': session['label'] if session else None, 'revision_of': task['revision_of'],
                'root_id': task['root_id'], 'creates_session': bool(task['creates_session'])}
        if task['attention']:
            view['attention'] = task['attention']
        if task['reason']:
            view['reason'] = task['reason']
        if task['report']:
            view['report'] = dict(json.loads(task['report']), untrusted=True)
        if task['state'] == 'completed':
            grant = self.principals.grant(task['principal'])
            used = self.store.revision_count(task['root_id'], connection)
            left = max((grant.max_revisions if grant else 0) - used, 0)
            view['next'] = {'revision_allowed': left > 0, 'revisions_left': left}
        return view

    # Оператор -------------------------------------------------------------

    def pending(self):
        return self.store.pending_tasks()

    def show(self, task_id):
        task = self.store.task(task_id)
        if not task:
            raise Refusal('unknown-task', 'такой задачи нет')
        session = self.store.session(task['session_id'])
        view = {key: task[key] for key in ('task_id', 'principal', 'request_id', 'session_id', 'creates_session',
                                           'revision_of', 'state', 'attention', 'reason', 'attempts',
                                           'deadline_minutes')}
        view['session'] = {key: session[key] for key in ('vm', 'name', 'label', 'project', 'status', 'hook_state')}
        view['instructions'] = contract.TextPolicy.safe_text(task['instructions'], contract.INSTRUCTIONS_MAX)
        view['timeline'] = self.store.timeline(task_id)
        if task['report']:
            view['report'] = json.loads(task['report'])
        return view

    def decide(self, operator, task_id, operation, expected, state, reason=None, session_status=None, **fields):
        """Решение оператора одной транзакцией: переход, сессия, аудит.

        expected может быть функцией от текущего состояния: тогда целевое
        состояние выбирается внутри транзакции (без гонки с исполнителем).
        """
        with self.store.transaction() as connection:
            task = self.store.task(task_id, connection)
            if not task:
                raise Refusal('unknown-task', 'такой задачи нет')
            if callable(expected):
                expected, state = expected(task['state'])
            try:
                self.store.move(connection, task_id, expected, state, operator, reason, **fields)
            except Conflict:
                raise Refusal('wrong-state', 'задача в состоянии %s: %s невозможно' % (task['state'], operation))
            if state in ('rejected', 'cancelled') and task['creates_session'] and task['state'] in (
                    'awaiting_approval', 'approved'):
                # Сессия ещё не создавалась: резерв снимается.
                self.store.update_session(connection, task['session_id'], status='released')
            if session_status:
                session = self.store.session(task['session_id'], connection)
                new_status = session_status(task, session)
                if new_status and new_status != session['status']:
                    self.store.update_session(connection, task['session_id'], status=new_status)
            self.store.audit(connection, operator, operation, {'task_id': task_id, 'reason': reason},
                             {'from': task['state'], 'to': state})
        return {'ok': True, 'task_id': task_id, 'state': state}

    def approve(self, operator, task_id):
        return self.decide(operator, task_id, 'approve', 'awaiting_approval', 'approved')

    def reject(self, operator, task_id, reason=None):
        return self.decide(operator, task_id, 'reject', 'awaiting_approval', 'rejected', reason)

    def cancel(self, operator, task_id):
        """Отмена: до доставки — сразу; после — через исполнителя (cancelling)."""
        def target(state):
            if state in ('awaiting_approval', 'approved'):
                return (state,), 'cancelled'
            return ('dispatching', 'running', 'needs_attention'), 'cancelling'
        return self.decide(operator, task_id, 'cancel', target, None)

    def resolve(self, operator, task_id, decision, reason=None):
        """Сбой разбирает оператор: задача — failed, сессия — по тому, что известно.

        Если до гостя ничего не доходило (ни одной попытки с ответом), резерв
        сессии снимается. Иначе исход неизвестен: сессия помечается прерванной
        и автоматически больше не используется (освободить — release-session).
        """
        if decision != 'fail':
            raise Refusal('bad-decision', 'в пилоте разбор сбоя — только fail')

        def session_status(task, session):
            if session['status'] == 'reserved' and not task['nonce']:
                return 'released'
            if session['status'] in ('reserved', 'live'):
                return 'interrupted'
            return None
        return self.decide(operator, task_id, 'resolve', 'needs_attention', 'failed', reason or 'решение оператора',
                           session_status=session_status)

    def release_session(self, operator, session_id):
        """Оператор исключает сессию из назначений, оставляя её в госте."""
        with self.store.transaction() as connection:
            session = self.store.session(session_id, connection)
            if not session:
                raise Refusal('unknown-session', 'такой сессии нет')
            active = self.store.active_task(session_id, ACTIVE, connection)
            if active:
                raise Refusal('session-busy', 'в сессии задача %s: сначала cancel или resolve' % active['task_id'])
            self.store.update_session(connection, session_id, status='released')
            self.store.audit(connection, operator, 'release_session', {'session_id': session_id},
                             {'from': session['status'], 'to': 'released'})
        return {'ok': True, 'session_id': session_id, 'status': 'released'}
