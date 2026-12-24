"""Исполнитель: подтверждённые задачи — в гостя, отчёты — обратно.

Единственный, кто обращается к гостю. Модель и оператор только меняют
состояние в базе; исполнитель видит approved, доставляет, опрашивает running
и выполняет cancelling. Один исполнитель на базу: второй не запускается
(flock на tasks.db.dispatcher).

Главное правило — не доставлять повторно вслепую:

  * перед обращением к гостю задача переходит в dispatching со свежим
    одноразовым маркером (nonce) и сроком годности запроса not_after;
  * ответа нет (ChannelLost) — задача остаётся в dispatching, и только после
    not_after + запас исполнитель смотрит маркеры в госте:
      delivered с этим nonce   -> running;
      каталога задачи нет      -> ничего не исполнено, срок запроса истёк:
                                  снова approved (не больше MAX_ATTEMPTS);
      undelivered с этим nonce -> needs_attention «не доставлено»: каталог
                                  задачи в госте создаётся один раз, и тот же
                                  task_id повторно не доставить (task-exists),
                                  поэтому автоповтора нет — оператор делает
                                  resolve fail, модель ставит новую задачу;
      только dispatch          -> needs_attention (решает оператор);
  * после рестарта исполнитель начинает с той же сверки: задачи, застрявшие в
    dispatching, сверяются, а не отправляются заново.
"""

import argparse
import contextlib
import fcntl
import hashlib
import json
import os
import sys
import threading
import time
from collections.abc import Iterator

from . import contract, paths
from .guest import ChannelLost, ChannelUnavailable, Delivery, GuestExecutor, GuestProtocol, RelayStream
from .policy import PrincipalsFile
from .service import ACTIVE, LIVE_SESSION
from .store import Conflict, TaskStore

MAX_ATTEMPTS = 3
ACTOR = 'dispatcher'
# Отказы гостя из-за владельца панели: сессии больше нельзя доверять ввод,
# пока оператор не разберётся (release-session или новая сессия).
OWNER_REFUSALS = ('owner-unconfirmed', 'owner-changed')
# Временное состояние панели (режим прокрутки): до каталога задачи в госте
# ничего не сделано — повтор позже, сессия не помечается.
TRANSIENT_REFUSALS = ('pane-busy',)
# Сколько проходов отмена ждёт, если гость отказал в Escape (панель в режиме
# прокрутки, Claude ещё не в реестре): Escape тогда не уходил, повтор безопасен.
CANCEL_WAITS = 5
UNDELIVERED = ('не доставлено (подтверждено гостем): тот же task_id повторно не доставляется — '
               'resolve fail, затем новая задача')


class DispatcherBusy(Exception):
    pass


class Dispatcher:
    """validator — проверка report.json (contract.ReportValidator); создаёт её тот,
    кто собирает исполнителя."""

    def __init__(self, store, principals, executor, validator: contract.ReportValidator, clock=time.time,
                 not_after_seconds=60, reconcile_margin=120, refresh_seconds=15, spool=contract.SPOOL, vm=None):
        self.store = store
        self.principals = principals
        self.executor = executor
        self.clock = clock
        self.not_after_seconds = not_after_seconds
        self.reconcile_margin = reconcile_margin
        self.refresh_seconds = refresh_seconds
        self.spool = spool
        # vm — исполнитель отвечает за задачи одной ВМ (канал у каждой свой).
        self.vm = vm
        self.validator = validator
        self.lock_descriptor = None
        self.last_refresh = 0.0

    # Один исполнитель на базу --------------------------------------------

    def acquire(self):
        # Один исполнитель на базу и ВМ: канал у каждой ВМ свой.
        path = str(self.store.path) + '.dispatcher' + ('-' + self.vm if self.vm else '')
        descriptor = os.open(path, os.O_RDWR | os.O_CREAT | os.O_CLOEXEC, 0o600)
        try:
            fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            os.close(descriptor)
            raise DispatcherBusy('исполнитель для этой базы уже запущен') from None
        self.lock_descriptor = descriptor

    def release(self):
        if self.lock_descriptor is not None:
            os.close(self.lock_descriptor)
            self.lock_descriptor = None

    def run(self, stop, interval=2.0):
        self.acquire()
        try:
            while not stop.is_set():
                self.step()
                stop.wait(interval)
        finally:
            self.release()

    @contextlib.contextmanager
    def cycle(self) -> Iterator[None]:
        """Один обмен с ВМ за раз, в том числе при отдельном процессе исполнителя."""
        path = str(self.store.path) + '.cycle' + ('-' + self.vm if self.vm else '')
        descriptor = os.open(path, os.O_RDWR | os.O_CREAT | os.O_CLOEXEC | os.O_NOFOLLOW, 0o600)
        try:
            fcntl.flock(descriptor, fcntl.LOCK_EX)
            yield
        finally:
            os.close(descriptor)

    def step(self) -> None:
        with self.cycle():
            for phase in (self.reconcile, self.dispatch, self.cancel, self.poll):
                phase()
            if self.clock() - self.last_refresh >= self.refresh_seconds:
                self.guarded(None, 'refresh', self.refresh)

    def guarded(self, task, operation, action, *arguments):
        """Сбой одной задачи не останавливает исполнителя: отметка и аудит, состояние прежнее."""
        try:
            return action(*arguments)
        except Exception as error:  # noqa: BLE001 — граница исполнителя
            problem = '%s: %s' % (type(error).__name__, str(error)[:200])
            try:
                with self.store.transaction() as connection:
                    if task is not None:
                        self.store.update(connection, task['task_id'], attention='сбой исполнителя: ' + problem)
                    self.store.audit(connection, ACTOR, operation + '_error',
                                     {'task_id': task['task_id'] if task else None}, {'error': type(error).__name__})
            except Exception:  # noqa: BLE001
                pass
            return None

    # Записи ---------------------------------------------------------------

    def tasks(self, state):
        return self.store.tasks_in_state(state, self.vm)

    def record(self, task_id, operation, detail, outcome, move=None, session=None, **fields):
        """Одна транзакция: переход (если задан), поля, сессия и запись аудита."""
        with self.store.transaction() as connection:
            if move:
                expected, state, reason = move
                self.store.move(connection, task_id, expected, state, ACTOR, reason, **fields)
            elif fields:
                self.store.update(connection, task_id, **fields)
            if session:
                session_id, values = session
                self.store.update_session(connection, session_id, **values)
            self.store.audit(connection, ACTOR, operation, dict(detail, task_id=task_id), outcome)

    # Доставка --------------------------------------------------------------

    def dispatch(self):
        for task in self.tasks('approved'):
            self.guarded(task, 'dispatch', self.dispatch_one, task)

    def dispatch_one(self, task):
        session = self.store.session(task['session_id'])
        grant = self.principals.grant(task['principal'])
        cwd = grant.project_dir(session['vm'], session['project']) if grant else None
        if cwd is None:
            self.record(task['task_id'], 'dispatch', {}, {'failed': 'forbidden'},
                        move=('approved', 'failed', 'права на ВМ или проект отозваны'))
            return
        if task['attempts'] >= MAX_ATTEMPTS:
            self.record(task['task_id'], 'dispatch', {}, {'attention': 'attempts'},
                        move=('approved', 'needs_attention', 'доставка не удалась %d раз' % task['attempts']))
            return
        nonce = contract.Identifiers.new_nonce()
        not_after = self.clock() + self.not_after_seconds
        try:
            self.record(task['task_id'], 'dispatch', {'attempt': task['attempts'] + 1}, {'state': 'dispatching'},
                        move=('approved', 'dispatching', None), nonce=nonce, not_after=not_after,
                        attempts=task['attempts'] + 1, attention=None)
        except Conflict:
            return
        assignment = contract.Assignment(task['task_id'], nonce, task['instructions'], task['revision_of'],
                                         self.spool).document().encode('utf-8')
        operation = 'task-create' if task['creates_session'] else 'task-deliver'
        try:
            result = self.executor.deliver(operation, task, session, assignment, nonce, not_after, cwd)
        except Exception as error:  # noqa: BLE001 — исход неизвестен: сверка по маркерам
            result = Delivery('uncertain', 'executor', type(error).__name__)
        self.settle(task, session, result)

    def settle(self, task, session, result):
        task_id = task['task_id']
        detail = {'operation': 'create' if task['creates_session'] else 'deliver', 'code': result.code}
        try:
            if result.outcome == 'delivered':
                self.record(task_id, 'delivered', detail, {'state': 'running'},
                            move=('dispatching', 'running', None),
                            session=(session['session_id'], {'status': 'live', 'hook_state': 'busy',
                                                             'checked_at': self.clock()}),
                            deadline_at=self.clock() + task['deadline_minutes'] * 60, attention=None)
            elif result.outcome == 'unavailable':
                # Ушёл только ping: ничего не сделано, повтор позже.
                self.record(task_id, 'dispatch_unavailable', detail, {'state': 'approved'},
                            move=('dispatching', 'approved', 'канал недоступен'),
                            attention='гость недоступен: %s' % result.message)
            elif result.outcome == 'refused':
                self.refused(task, session, result, detail)
            else:
                self.record(task_id, 'dispatch_uncertain', detail, {'state': 'dispatching'},
                            attention='доставка не подтверждена (%s): сверка по маркерам после срока запроса'
                            % result.message)
        except Conflict:
            # Пока шла доставка, оператор отменил задачу: её доведёт cancel().
            pass

    def refused(self, task, session, result, detail):
        task_id = task['task_id']
        if result.code == 'expired':
            self.record(task_id, 'dispatch_refused', detail, {'state': 'approved'},
                        move=('dispatching', 'approved', 'запрос пролежал в канале дольше срока'))
            return
        folder_created = bool(result.detail.get('folder_created'))
        if result.code in TRANSIENT_REFUSALS and not folder_created:
            # Попытка не считается: в госте ничего не сделано, ждём, пока панель
            # освободится (как при занятом порте, но без лимита попыток).
            self.record(task_id, 'dispatch_refused', detail, {'state': 'approved'},
                        move=('dispatching', 'approved', '%s: %s' % (result.code, result.message)),
                        attention='панель занята (%s): повтор позже' % result.message,
                        attempts=task['attempts'])
            return
        if folder_created and result.code not in OWNER_REFUSALS:
            # Каталог задачи создан, ввода не было: тот же task_id не доставить.
            self.record(task_id, 'dispatch_refused', detail, {'state': 'needs_attention'},
                        move=('dispatching', 'needs_attention', '%s: %s' % (result.code, result.message)),
                        attention=UNDELIVERED)
            return
        if result.code in OWNER_REFUSALS:
            # Ввода в чужую панель не было: гость отказал до него. Задача ждёт
            # оператора, сессия помечается interrupted — автоматически в неё
            # больше ничего не уходит.
            interrupted = None if task['creates_session'] else {'status': 'interrupted'}
            self.record(task_id, 'dispatch_refused', detail, {'state': 'needs_attention'},
                        move=('dispatching', 'needs_attention', '%s: %s' % (result.code, result.message)),
                        session=(session['session_id'], interrupted) if interrupted else None,
                        attention='гость не подтвердил владельца панели: ввода не было'
                        if result.code != 'owner-changed' or not result.detail.get('pasted')
                        else 'владелец панели сменился: ссылка вставлена, но не отправлена')
            return
        if result.code == 'task-exists':
            self.record(task_id, 'dispatch_refused', detail, {'state': 'needs_attention'},
                        move=('dispatching', 'needs_attention', 'в госте уже есть каталог этой задачи'))
            return
        released = {'status': 'released'} if task['creates_session'] else None
        self.record(task_id, 'dispatch_refused', detail, {'state': 'failed'},
                    move=('dispatching', 'failed', '%s: %s' % (result.code, result.message)),
                    session=(session['session_id'], released) if released else None)

    # Сверка после сбоя ---------------------------------------------------------

    def reconcile(self):
        for task in self.tasks('dispatching'):
            if self.clock() < (task['not_after'] or 0) + self.reconcile_margin:
                continue
            self.guarded(task, 'reconcile', self.reconcile_one, task)

    def reconcile_one(self, task):
        session = self.store.session(task['session_id'])
        try:
            reply, _ = self.executor.status(task, session)
        except (ChannelUnavailable, ChannelLost) as problem:
            self.record(task['task_id'], 'reconcile', {}, {'unreachable': True},
                        attention='сверка невозможна: %s' % problem)
            return
        if not reply.get('ok'):
            # Ответ-ошибка — не «ничего не доставлено»: по нему не решаем.
            self.record(task['task_id'], 'reconcile', {}, {'guest_error': reply.get('error')},
                        attention='сверка: гость ответил ошибкой %s' % reply.get('error'))
            return
        markers = reply.get('markers') or {}
        ours = lambda name: (markers.get(name) or {}).get('nonce') == task['nonce']  # noqa: E731
        try:
            if ours('delivered'):
                self.record(task['task_id'], 'reconcile', {}, {'found': 'delivered'},
                            move=('dispatching', 'running', 'сверка: доставлено'),
                            session=(session['session_id'], {'status': 'live'}),
                            deadline_at=self.clock() + task['deadline_minutes'] * 60, attention=None)
            elif not reply.get('exists'):
                self.record(task['task_id'], 'reconcile', {}, {'found': 'nothing'},
                            move=('dispatching', 'approved', 'сверка: в госте ничего не исполнено'),
                            attention=None)
            elif ours('undelivered'):
                self.record(task['task_id'], 'reconcile', {}, {'found': 'undelivered'},
                            move=('dispatching', 'needs_attention', 'сверка: ' + UNDELIVERED),
                            attention=UNDELIVERED)
            else:
                self.record(task['task_id'], 'reconcile', {}, {'found': 'intent-only'},
                            move=('dispatching', 'needs_attention',
                                  'сверка: в госте только намерение доставки, исход неизвестен'))
        except Conflict:
            return

    # Отчёты ------------------------------------------------------------------

    def poll(self):
        for task in self.tasks('running'):
            self.guarded(task, 'poll', self.poll_one, task)

    def poll_one(self, task):
        session = self.store.session(task['session_id'])
        if task['deadline_at'] and self.clock() > task['deadline_at']:
            self.record(task['task_id'], 'deadline', {}, {'state': 'timed_out'},
                        move=('running', 'timed_out', 'срок задачи истёк'))
            return
        try:
            reply, report = self.executor.status(task, session)
        except (ChannelUnavailable, ChannelLost):
            return
        if not reply.get('ok'):
            return
        hook = reply.get('hook') or {}
        seen = {'hook_state': hook.get('state'), 'checked_at': self.clock()}
        try:
            if report:
                self.take_report(task, session, report, seen)
            elif not reply.get('alive'):
                self.record(task['task_id'], 'session_gone', {}, {'state': 'needs_attention'},
                            move=('running', 'needs_attention', 'сессия закрылась без отчёта'),
                            session=(session['session_id'], dict(seen, status='gone')))
            else:
                attention = None
                if hook.get('state') == 'needs_input':
                    attention = 'рабочий ждёт человека: запрос разрешения или вопрос в сессии'
                elif hook.get('state') == 'idle' and hook.get('task') == task['task_id']:
                    attention = 'ход рабочего закончился, отчёта нет'
                if attention != task['attention']:
                    self.record(task['task_id'], 'attention', {}, {'attention': attention},
                                session=(session['session_id'], seen), attention=attention)
                else:
                    with self.store.transaction() as connection:
                        self.store.update_session(connection, session['session_id'], **seen)
        except Conflict:
            return

    def take_report(self, task, session, report, seen):
        report_sha = hashlib.sha256(report).hexdigest()
        try:
            clean = self.validator.validate(report, task['task_id'], task['nonce'])
        except contract.ReportProblem as problem:
            if report_sha != task['report_sha']:
                self.record(task['task_id'], 'report_invalid', {'report_sha256': report_sha, 'bytes': len(report)},
                            {'problem': problem.code}, session=(session['session_id'], seen),
                            attention='отчёт не принят: %s' % problem, report_sha=report_sha)
            return
        self.record(task['task_id'], 'report', {'report_sha256': report_sha, 'bytes': len(report)},
                    {'state': 'completed', 'outcome': clean['outcome'], 'findings': len(clean['findings'])},
                    move=('running', 'completed', None), session=(session['session_id'], seen),
                    report=json.dumps(clean, ensure_ascii=False), report_sha=report_sha, attention=None)

    # Отмена ---------------------------------------------------------------------

    def cancel(self):
        for task in self.tasks('cancelling'):
            self.guarded(task, 'cancel', self.cancel_one, task)

    def cancel_one(self, task):
        """Отмена в госте: намерение, маркер или надгробие (запоздавшая доставка
        получит task-exists) и Escape, если сессия занята этой задачей.

        Повтор после потерянного ответа безопасен: гость Escape второй раз не
        шлёт, а отдаёт записанный исход; если исход не записан (outcome=unknown)
        или Escape был нужен, но не ушёл — задача уходит оператору
        (needs_attention), сессия помечается interrupted.
        """
        session = self.store.session(task['session_id'])
        try:
            reply = self.executor.cancel(task, session, self.clock() + self.not_after_seconds)
        except (ChannelUnavailable, ChannelLost) as problem:
            self.record(task['task_id'], 'cancel', {}, {'unreachable': True},
                        attention='отмена ждёт гостя: %s (повтор Escape не шлёт)' % problem)
            return
        if not reply.get('ok'):
            self.record(task['task_id'], 'cancel', {}, {'guest_error': reply.get('error')},
                        attention='отмена: гость ответил ошибкой %s' % reply.get('error'))
            return
        if 'outcome' not in reply:
            # Гость до 0010: без намерения и исхода, interrupted — был ли Escape.
            reply = dict(reply, outcome='recorded', escape='sent' if reply.get('interrupted') else 'not-needed')
        escape = reply.get('escape')
        outcome = {'escape': escape, 'repeat': bool(reply.get('repeat')), 'tombstone': bool(reply.get('tombstone'))}
        if reply.get('outcome') == 'recorded' and escape == 'refused' and reply.get('retryable') \
                and self.cancel_waits(task['task_id']) < CANCEL_WAITS:
            # Escape точно не уходил: следующий проход повторит попытку.
            self.record(task['task_id'], 'cancel_wait', {}, dict(outcome, state='cancelling'),
                        attention='отмена ждёт панель: %s' % reply.get('escape_problem'))
            return
        if reply.get('outcome') != 'recorded' or escape not in ('sent', 'not-needed'):
            if reply.get('outcome') != 'recorded':
                reason = 'отмена: исход Escape неизвестен (ответ потерян до записи исхода) — сверить сессию'
            else:
                reason = 'отмена записана, но Escape не отправлен (%s): %s' % (
                    escape, reply.get('escape_problem') or 'tmux не принял')
            status = {'status': 'interrupted'} if session['status'] in ('live', 'reserved', 'interrupted') else None
            try:
                self.record(task['task_id'], 'cancel', {}, dict(outcome, state='needs_attention'),
                            move=('cancelling', 'needs_attention', reason),
                            session=(session['session_id'], status) if status else None, attention=reason)
            except Conflict:
                pass
            return
        interrupted = escape == 'sent'
        busy = (reply.get('hook') or {}).get('state') in ('busy', 'needs_input', 'starting')
        if session['status'] == 'reserved' and not reply.get('alive'):
            status = 'released'
        elif reply.get('alive') and (interrupted or busy or session['status'] == 'reserved'):
            # После Escape хук Stop не приходит; созданная без подтверждения — тоже неизвестна.
            status = 'interrupted'
        elif not reply.get('alive') and session['status'] in ('live', 'interrupted'):
            status = 'gone'
        else:
            status = None
        try:
            self.record(task['task_id'], 'cancel', {}, dict(outcome, state='cancelled', interrupted=interrupted),
                        move=('cancelling', 'cancelled', 'отменено оператором'),
                        session=(session['session_id'], {'status': status}) if status else None,
                        attention=None)
        except Conflict:
            return

    def cancel_waits(self, task_id):
        return self.store.audit_count('cancel_wait', task_id)

    # Состояние сессий -------------------------------------------------------------

    def active_task(self, session_id):
        return self.store.active_task(session_id, ACTIVE)

    def refresh(self) -> bool:
        self.last_refresh = self.clock()
        # live — обновить состояние; reserved и interrupted без активной задачи —
        # вернуть место, если в госте сессии нет.
        sessions = [session for session in self.store.sessions_in_status(LIVE_SESSION, self.vm)
                    if session['status'] == 'live' or not self.active_task(session['session_id'])]
        for start in range(0, len(sessions), 16):
            batch = sessions[start:start + 16]
            try:
                reply = self.executor.sessions(batch)
            except (ChannelUnavailable, ChannelLost):
                return False
            states = {item['session']: item for item in reply.get('sessions') or []}
            if not all(isinstance(states.get(row['name'], {}).get('alive'), bool) for row in batch):
                return False
            with self.store.transaction() as connection:
                for session in batch:
                    item = states[session['name']]
                    values = {'hook_state': (item.get('hook') or {}).get('state'), 'checked_at': self.clock()}
                    if not item.get('alive'):
                        values['status'] = 'released' if session['status'] == 'reserved' else 'gone'
                    self.store.update_session(connection, session['session_id'], **values)
        return True


class DispatcherCommand:
    """Командная строка исполнителя для настоящей ВМ."""

    @staticmethod
    def run(argv=None):
        """Исполнитель для настоящей ВМ: канал через manage.sh vm-task-relay.

            python3 -m taskd.dispatcher --vm vm-07
        """
        parser = argparse.ArgumentParser(description='Исполнитель сервиса задач Atrice')
        parser.add_argument('--vm', required=True)
        parser.add_argument('--interval', type=float, default=5.0)
        parser.add_argument('--once', action='store_true', help='один проход и выход')
        parser.add_argument('--ping', action='store_true', help='только ping гостевой службы, без задач')
        arguments = parser.parse_args(argv)
        if not contract.VM_ID.match(arguments.vm):
            print('ВМ в формате vm-07', flush=True)
            return 2
        manage = paths.V2 / 'manage.sh'
        executor = GuestExecutor(GuestProtocol(lambda: RelayStream(manage, arguments.vm)))
        if arguments.ping:
            try:
                reply = executor.ping()
            except OSError as problem:
                reply = None
                print('канал не открылся: %s' % problem.strerror)
            print(json.dumps(reply, ensure_ascii=False) if reply else 'нет ответа на ping: порт занят или служба не запущена')
            return 0 if reply and 'tasks' in (reply.get('features') or []) else 1
        store = TaskStore(paths.StatePaths.store_path())
        # Права перечитываются на каждом шаге: проект, разрешённый в TUI после
        # запуска исполнителя, действует без перезапуска.
        principals = PrincipalsFile(str(paths.StatePaths.principals_path()))
        dispatcher = Dispatcher(store, principals, executor, contract.ReportValidator(), vm=arguments.vm)
        if arguments.once:
            dispatcher.acquire()
            try:
                dispatcher.step()
            finally:
                dispatcher.release()
            return 0
        stop = threading.Event()
        try:
            dispatcher.run(stop, arguments.interval)
        except DispatcherBusy as problem:
            print(problem, flush=True)
            return 1
        except KeyboardInterrupt:
            stop.set()
        return 0


if __name__ == '__main__':
    sys.exit(DispatcherCommand.run())
