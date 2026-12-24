"""Мост чата /orchestrator к сервису задач: инструменты, подтверждение, исполнение.

TUI (Go) сам разговаривает с LiteLLM: ключ модели остаётся в его процессе и
сюда не передаётся. Когда модель вызывает инструмент, TUI передаёт вызов
сюда, а результат — обратно модели. Этот процесс — та же хостовая сторона,
что и taskd.loop с operator_cli и dispatcher, только в одном месте:

  модель    - call: submit_task, list_sessions, start_task, get_task через TaskService
              от имени принципала чата (tui-chat): права, лимиты, ключи
              повтора и аудит — те же;
  оператор  — человек в TUI: describe показывает назначение, approve или
              reject решают его (принципал оператора tui-operator), cancel
              отменяет; отдельных команд оператора не нужно;
  исполнение — после approve мост сам запускает исполнителя (Dispatcher) для
              ВМ задачи в своём потоке; если для этой ВМ уже работает
              отдельный исполнитель, мост его не дублирует.

Права чата — раздел principals.tui-chat в principals.json. По умолчанию их
нет: модель ничего не видит и ничего не может назначить. Разрешить проект в
ВМ (имя проекта и каталог в госте) может только человек — экраном
«Проекты в ВМ» в /orchestrator или ответом на вопрос Atrice в чате; модель
этих операций не видит.

Протокол — строки JSON на stdin/stdout: запрос {"id", "op", ...}, ответ
{"id", "ok", ...}. Модели уходит только поле result ответа call; поле ui —
для экрана: в нём каталог проекта в госте, имя сессии tmux и текст
поручения, которые модели не нужны. Хостовых путей, адреса модели и ключей
в ответах нет.

    python3 -E -s -m taskd.chat_bridge         (TUI запускает сам, из v2/)
"""

import contextlib
import fcntl
import json
import os
import posixpath
import sys
import threading
import traceback
from urllib.parse import urlsplit

from pilot.service import SensitiveText

from . import contract, paths
from .dispatcher import Dispatcher, DispatcherBusy
from .guest import GuestExecutor, GuestProtocol, RelayStream
from .policy import (  # noqa: F401 — GrantProblem и PrincipalsFile импортируются отсюда снаружи
    GrantProblem, PolicyError, PrincipalsFile, ProjectGrant)
from .service import ACTIVE, FINAL, Refusal, TaskService
from .stand import StandGuest
from .store import TaskStore

CHAT_PRINCIPAL = 'tui-chat'
CHAT_OPERATOR = 'tui-operator'
CHAT_SCHEMAS = {
    'submit_task': {
        **contract.SUBMIT_SCHEMAS['submit_task'],
        'description': (
            'Основной способ поручить работу Claude. Если известны vm и project, сразу вызови submit_task '
            'без list_sessions. Atrice выберет свободную сессию проекта или создаст новую с именем label. '
            'При повторе сохрани request_id и все параметры. Для нового поручения выбери новый request_id. '
            'Запуск подтверждает оператор.'
        ),
    },
    **contract.TOOL_SCHEMAS,
    'start_task': {
        **contract.TOOL_SCHEMAS['start_task'],
        'description': (
            'Только для явно выбранной сессии, запроса новой сессии или доработки. '
            + contract.TOOL_SCHEMAS['start_task']['description']
        ),
    },
}


class DispatcherThreads:
    """Исполнители по ВМ в потоках моста; занятая другим процессом ВМ — external."""

    def __init__(self, factory, interval=1.0):
        self.factory = factory
        self.interval = interval
        self.running = {}
        self.external = set()
        self.lock = threading.Lock()

    def state(self, vm):
        entry = self.running.get(vm)
        if entry and entry[0].is_alive():
            return 'running'
        return 'external' if vm in self.external else 'stopped'

    def ensure(self, vm):
        with self.lock:
            entry = self.running.get(vm)
            if entry and entry[0].is_alive():
                return 'running'
            dispatcher = self.factory(vm)
            try:
                dispatcher.acquire()
            except DispatcherBusy:
                self.external.add(vm)
                return 'external'
            except OSError as error:
                print('исполнитель %s не запущен: %s' % (vm, error), file=sys.stderr, flush=True)
                return 'stopped'
            self.external.discard(vm)
            stop = threading.Event()
            thread = threading.Thread(target=self.loop, args=(dispatcher, stop), name='dispatcher-' + vm, daemon=True)
            self.running[vm] = (thread, stop)
            thread.start()
            return 'running'

    def refresh(self, vm: str) -> bool:
        """Сверка перед назначением без старта второго цикла доставки."""
        dispatcher = self.factory(vm)
        try:
            with dispatcher.cycle():
                return dispatcher.refresh()
        except OSError:
            return False

    def loop(self, dispatcher, stop):
        try:
            while not stop.is_set():
                try:
                    dispatcher.step()
                except Exception:  # noqa: BLE001 — сбой шага не останавливает доставку
                    print('сбой шага исполнителя %s:' % dispatcher.vm, file=sys.stderr, flush=True)
                    traceback.print_exc(file=sys.stderr)
                stop.wait(self.interval)
        finally:
            dispatcher.release()

    def stop(self):
        with self.lock:
            entries = list(self.running.values())
            self.running.clear()
        for thread, stop in entries:
            stop.set()
        for thread, _ in entries:
            thread.join(5)


class ChatBridge:
    """validator — проверка отчётов для исполнителей моста; создаёт её BridgeProcess.build."""

    def __init__(self, store, principals_file, executor_for, validator: contract.ReportValidator, sensitive=None,
                 spool=contract.SPOOL, dispatcher_options=None, interval=1.0, executor_kind='relay',
                 *, service_factory: type[TaskService] = TaskService):
        self.store = store
        self.principals = principals_file
        self.executor_kind = executor_kind
        options = dict(dispatcher_options or {})
        self.dispatchers = DispatcherThreads(
            lambda vm: Dispatcher(store, principals_file, executor_for(vm), validator, spool=spool, vm=vm, **options),
            interval)
        self.service = service_factory(store, principals_file, sensitive, refresh_sessions=self.dispatchers.refresh)

    # Протокол -------------------------------------------------------------

    def handle(self, request):
        operation = request.get('op')
        handler = getattr(self, 'op_' + str(operation).replace('-', '_'), None)
        if handler is None or not isinstance(request, dict):
            return {'ok': False, 'error': 'unknown-op', 'message': 'неизвестная операция моста'}
        try:
            return handler(request)
        except Refusal as refusal:
            return refusal.result()
        except GrantProblem as problem:
            return {'ok': False, 'error': 'bad-grant', 'message': str(problem)}
        except PolicyError as problem:
            return {'ok': False, 'error': 'config', 'message': 'principals.json: %s' % problem}

    def close(self):
        self.dispatchers.stop()

    # Модель -------------------------------------------------------------------

    def op_hello(self, request):
        tools = [{'type': 'function', 'function': {'name': name, 'description': schema['description'],
                                                   'parameters': schema['parameters']}}
                 for name, schema in CHAT_SCHEMAS.items()]
        # После перезапуска TUI незавершённые задачи доводятся до конца.
        for vm in self.active_vms():
            self.dispatchers.ensure(vm)
        return {'ok': True, 'tools': tools, 'principal': CHAT_PRINCIPAL, 'executor': self.executor_kind,
                'grants': self.principals.grants(CHAT_PRINCIPAL), 'config_problem': self.principals.problem()}

    def op_call(self, request):
        name, arguments = request.get('name'), request.get('arguments')
        if not isinstance(arguments, dict):
            result = {'ok': False, 'error': 'bad-arguments', 'message': 'аргументы — объект JSON'}
        elif not isinstance(name, str) or name not in CHAT_SCHEMAS:
            result = {'ok': False, 'error': 'unknown-tool', 'message': 'такого инструмента нет: доступны %s'
                      % ', '.join(CHAT_SCHEMAS)}
        else:
            try:
                if name == 'submit_task':
                    result = self.service.submit_task(CHAT_PRINCIPAL, arguments)
                else:
                    result = self.service.call(CHAT_PRINCIPAL, name, arguments)
            except PolicyError as problem:
                result = {'ok': False, 'error': 'config', 'message': 'права чата не прочитаны: %s' % problem}
        if name not in ('start_task', 'submit_task'):
            return {'ok': True, 'result': result, 'ui': {}}
        ui = {}
        if result.get('ok'):
            ui = self.describe(result['task_id'])
        elif result.get('error') == 'forbidden' and isinstance(arguments, dict) \
                and isinstance(arguments.get('vm'), str) and contract.VM_ID.fullmatch(arguments['vm']):
            project = arguments.get('project')
            ui = {'missing_grant': {'vm': arguments['vm'],
                                    'project': project if isinstance(project, str) and
                                    contract.PROJECT.fullmatch(project) else None}}
        elif result.get('error') == 'project-required':
            try:
                grant = self.principals.grant(CHAT_PRINCIPAL)
            except PolicyError:
                grant = None
            vm_grant = grant.vm(arguments.get('vm')) if grant else None
            ui = {'projects': sorted(vm_grant.projects) if vm_grant else []}
        return {'ok': True, 'result': result, 'ui': ui}

    # Человек в TUI ---------------------------------------------------------------

    def own_task(self, request):
        task_id = request.get('task_id')
        task = self.store.task(task_id) if isinstance(task_id, str) and contract.TASK_ID.fullmatch(task_id) else None
        if not task or task['principal'] != CHAT_PRINCIPAL:
            raise Refusal('unknown-task', 'такой задачи чата нет')
        return task

    def describe(self, task_id):
        """Что увидит человек перед подтверждением: ВМ, проект и каталог, сессия, поручение."""
        task = self.store.task(task_id)
        session = self.store.session(task['session_id'])
        try:
            grant = self.principals.grant(task['principal'])
        except PolicyError:
            grant = None
        folder = grant.project_dir(session['vm'], session['project']) if grant else None
        return {'task_id': task_id, 'state': task['state'], 'vm': session['vm'], 'project': session['project'],
                'folder': folder, 'label': session['label'], 'session_id': session['session_id'],
                'session_name': session['name'], 'creates_session': bool(task['creates_session']),
                'revision_of': task['revision_of'], 'deadline_minutes': task['deadline_minutes'],
                'instructions': contract.TextPolicy.safe_text(task['instructions'], contract.INSTRUCTIONS_MAX)}

    def op_describe(self, request):
        return dict(self.describe(self.own_task(request)['task_id']), ok=True)

    def op_approve(self, request):
        task = self.own_task(request)
        result = self.service.approve(CHAT_OPERATOR, task['task_id'])
        return dict(result, dispatcher=self.dispatchers.ensure(self.store.session(task['session_id'])['vm']))

    def op_reject(self, request):
        task = self.own_task(request)
        return self.service.reject(CHAT_OPERATOR, task['task_id'], 'отклонено в чате')

    def op_cancel(self, request):
        task = self.own_task(request)
        result = self.service.cancel(CHAT_OPERATOR, task['task_id'])
        if result['state'] == 'cancelling':
            result['dispatcher'] = self.dispatchers.ensure(self.store.session(task['session_id'])['vm'])
        return result

    def op_status(self, request):
        task = self.own_task(request)
        session = self.store.session(task['session_id'])
        timeline = self.store.timeline(task['task_id'])
        view = {'ok': True, 'task_id': task['task_id'], 'state': task['state'],
                'final': task['state'] in FINAL, 'attention': task['attention'],
                'reason': timeline[-1]['reason'] if timeline else None,
                'session': {'session_id': session['session_id'], 'name': session['name'], 'label': session['label'],
                            'vm': session['vm'], 'project': session['project'], 'status': session['status']}}
        if task['report']:
            report = json.loads(task['report'])
            view['report'] = {'outcome': report['outcome'], 'summary': report['summary'],
                              'findings': len(report['findings']), 'untrusted': True}
        vm = session['vm']
        if task['state'] in ACTIVE and self.dispatchers.state(vm) != 'running':
            # Внешний исполнитель мог завершиться, свой поток — упасть: пробуем снова.
            self.dispatchers.ensure(vm)
        view['dispatcher'] = self.dispatchers.state(vm)
        return view

    def op_resolve(self, request):
        task = self.own_task(request)
        return self.service.resolve(CHAT_OPERATOR, task['task_id'], 'fail', 'решение оператора в чате')

    def op_release(self, request):
        session_id = request.get('session_id')
        session = self.store.session(session_id) if isinstance(session_id, str) and \
            contract.SESSION_ID.fullmatch(session_id) else None
        if not session or session['principal'] != CHAT_PRINCIPAL:
            raise Refusal('unknown-session', 'такой сессии чата нет')
        return self.service.release_session(CHAT_OPERATOR, session_id)

    def op_tasks(self, request):
        rows = self.store.recent_tasks(CHAT_PRINCIPAL, 10)
        return {'ok': True, 'tasks': [{key: row[key] for key in ('task_id', 'state', 'label', 'vm')} for row in rows]}

    def op_grants(self, request):
        return {'ok': True, 'grants': self.principals.grants(CHAT_PRINCIPAL),
                'config_problem': self.principals.problem()}

    def op_grant(self, request):
        vm, folder = request.get('vm'), request.get('folder')
        project = request.get('project') or (ProjectGrant.name_from_folder(folder) if isinstance(folder, str) else None)
        if project is None:
            raise GrantProblem('имя проекта не выводится из каталога: задайте его явно')
        self.principals.allow(CHAT_PRINCIPAL, vm, project, folder)
        with self.store.transaction() as connection:
            self.store.audit(connection, CHAT_OPERATOR, 'grant', {'principal': CHAT_PRINCIPAL, 'vm': vm,
                                                                  'project': project}, {'ok': True})
        return {'ok': True, 'vm': vm, 'project': project, 'folder': folder,
                'grants': self.principals.grants(CHAT_PRINCIPAL)}

    def op_revoke(self, request):
        vm, project = request.get('vm'), request.get('project')
        removed = self.principals.revoke(CHAT_PRINCIPAL, vm, project)
        if removed:
            with self.store.transaction() as connection:
                self.store.audit(connection, CHAT_OPERATOR, 'revoke', {'principal': CHAT_PRINCIPAL, 'vm': vm,
                                                                       'project': project}, {'ok': True})
        return {'ok': True, 'removed': removed, 'grants': self.principals.grants(CHAT_PRINCIPAL)}

    def active_vms(self):
        return self.store.vms_with_tasks(CHAT_PRINCIPAL, ACTIVE)


class BridgeProcess:
    """Процесс моста: сборка из состояния хоста и цикл строк JSON."""

    @staticmethod
    def sensitive_from_profile(state):
        """Адрес модели из профиля /orchestrator (без ключа): в поручения он не пропускается."""
        try:
            with open(os.path.join(state, 'litellm.json'), encoding='utf-8') as handle:
                base = json.load(handle).get('base_url') or ''
        except (OSError, ValueError, AttributeError):
            base = ''
        values = [base] if base else []
        host = urlsplit(base).hostname if base else None
        if host:
            values.append(host)
        return SensitiveText(values)

    @staticmethod
    def build():
        state = str(paths.StatePaths.state_dir())
        os.makedirs(state, mode=0o700, exist_ok=True)
        store = TaskStore(paths.StatePaths.store_path())
        principals = PrincipalsFile(str(paths.StatePaths.principals_path()))
        validator = contract.ReportValidator()
        stand_root = os.environ.get('ATRICE_TASKD_STAND_ROOT')
        if stand_root:
            # Только для автоматических проверок: гость стенда вместо ВМ.
            guest = StandGuest(stand_root)
            return ChatBridge(store, principals, lambda vm: guest.executor, validator,
                              BridgeProcess.sensitive_from_profile(state), spool=str(guest.spool),
                              executor_kind='stand',
                              dispatcher_options={'not_after_seconds': 20, 'refresh_seconds': 2}), guest
        manage = paths.V2 / 'manage.sh'

        def executor_for(vm):
            return GuestExecutor(GuestProtocol(lambda: RelayStream(manage, vm)))
        return ChatBridge(store, principals, executor_for, validator, BridgeProcess.sensitive_from_profile(state)), None

    @staticmethod
    def serve(bridge, source, sink):
        for raw in source:
            try:
                request = json.loads(raw)
            except ValueError:
                request = None
            if not isinstance(request, dict):
                reply = {'ok': False, 'error': 'bad-request', 'message': 'запрос — объект JSON в одной строке'}
            else:
                try:
                    reply = bridge.handle(request)
                except Exception as error:  # noqa: BLE001 — граница моста: TUI получает ответ, а не тишину
                    reply = {'ok': False, 'error': 'bridge-error', 'message': type(error).__name__}
                reply = dict(reply, id=request.get('id'))
            sink.write(json.dumps(reply, ensure_ascii=False) + '\n')
            sink.flush()

    @staticmethod
    def run():
        bridge, guest = BridgeProcess.build()
        try:
            BridgeProcess.serve(bridge, sys.stdin, sys.stdout)
        finally:
            bridge.close()
            if guest is not None:
                guest.close()
        return 0


# Прежние имена модуля (их импортируют тесты и внешние вызовы).
project_name = ProjectGrant.name_from_folder
serve = BridgeProcess.serve


if __name__ == '__main__':
    sys.exit(BridgeProcess.run())
