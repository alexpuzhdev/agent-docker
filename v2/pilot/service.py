"""Сервис оркестратора: права, подтверждения, аудит и защита от повторов.

Модель здесь только предлагает действия. Всё, что решает, можно ли их
выполнить, живёт в этом модуле и не зависит от текста, который пришлёт
модель:

  * права — какой принципал какие сессии видит и в какие может назначать;
  * подтверждение — назначение не уходит рабочему, пока его не одобрил
    оператор (или оператор заранее не одобрил конкретные сессии пилота);
  * защита от повтора — одинаковое назначение возвращает уже созданную
    задачу, в занятую сессию второе назначение не уходит, число доработок
    ограничено;
  * аудит — журнал JSONL с цепочкой хешей: каждое обращение, решение и
    переход состояния, без учётных данных;
  * изоляция модели — текст задачи с адресом или учётными данными
    корпоративной модели отклоняется, а рабочий процесс запускается с
    явно собранным окружением, не наследуя окружение оркестратора.

Минимальный контракт для модели — три операции:
  list_sessions()                          -> сессии, доступные принципалу;
  assign_task(session_id, instructions,
              revision_of=None)            -> задача (новая или уже бывшая);
  get_task(task_id, wait_seconds=0)        -> состояние и, если готов, итог.
Подтверждение (approve/reject) намеренно в этот контракт не входит: это
операция оператора, а не модели.
"""

import hashlib
import json
import math
import os
import re
import subprocess
import sys
import tempfile
import threading
import time
import unicodedata
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Protocol

INSTRUCTIONS_LIMIT = 4000
RESULT_LIMIT = 8000
WAIT_LIMIT_SECONDS = 30
STABLE_ID = re.compile(r'^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$')


class TerminalSafeText:
    """Текст, который безопасно показать оператору в терминале.

    Допускаются перевод строки и табуляция. Возврат каретки, прочие
    управляющие (C0, DEL, C1) и символы форматирования (категория Cf:
    переключатели направления, невидимые пробелы) отклоняются: ими модель
    могла бы показать оператору одно, а отправить рабочему другое.
    """

    ALLOWED_CONTROLS = {'\n', '\t'}

    @classmethod
    def acceptable(cls, text):
        return not any(character not in cls.ALLOWED_CONTROLS
                       and unicodedata.category(character) in ('Cc', 'Cf')
                       for character in text)


class ServiceRefusal(Exception):
    """Отказ сервиса с машинным кодом: модель получает его как результат."""

    def __init__(self, code, message):
        super().__init__(message)
        self.code = code
        self.message = message

    def as_result(self):
        return {'ok': False, 'error': self.code, 'message': self.message}


@dataclass(frozen=True)
class SessionRecord:
    """Рабочая сессия. id стабилен: в atrice это UUID разговора claude."""
    id: str
    label: str
    purpose: str

    def public(self):
        return {'session_id': self.id, 'label': self.label, 'purpose': self.purpose}


class SessionDirectory(Protocol):
    """Откуда берутся сессии. Вторая реализация — читающий адаптер к
    `sessions.py history`, когда пилот дойдёт до настоящих гостей."""

    def list_sessions(self) -> list[SessionRecord]: ...


class WorkerPool(Protocol):
    """Куда уходит задача. Реализация записи в управляемые сессии — вне пилота."""

    def start(self, session: SessionRecord, task_id: str, instructions: str) -> None: ...

    def poll(self, task_id: str) -> tuple[str, str | None]: ...


class AccessPolicy:
    """Какие сессии видит и может занимать каждый принципал."""

    def __init__(self, grants: dict[str, set[str]]):
        self.grants = {principal: set(sessions) for principal, sessions in grants.items()}

    def allowed(self, principal, session_id):
        return session_id in self.grants.get(principal, set())

    def visible(self, principal, sessions):
        return [session for session in sessions if self.allowed(principal, session.id)]


class ApprovalGate:
    """Подтверждение назначения оператором.

    preapproved — сессии, которые оператор одобрил заранее при запуске пилота
    (сам факт заранее данного одобрения пишется в аудит). Всё прочее ждёт
    явного approve/reject.
    """

    def __init__(self, preapproved_sessions=(), operator='operator'):
        self.preapproved_sessions = frozenset(preapproved_sessions)
        self.operator = operator

    def preapproved(self, session_id):
        return session_id in self.preapproved_sessions


class AuditLog:
    """Журнал только на дозапись с цепочкой хешей.

    Каждая запись содержит хеш предыдущей, поэтому удаление или правка
    записи в середине видна verify(). Учётные данные сюда не попадают:
    сервис их не знает, а текст задачи с ними отклоняется до записи.
    """

    GENESIS = '0' * 64

    def __init__(self, path):
        self.path = Path(path)
        self.lock = threading.Lock()
        self.previous_hash = self.GENESIS
        self.sequence = 0
        if self.path.exists():
            for record in self.records():
                self.previous_hash = record['hash']
                self.sequence = record['seq']

    def append(self, principal, operation, detail, outcome):
        with self.lock:
            self.sequence += 1
            record = {'seq': self.sequence, 'time': round(time.time(), 3),
                      'principal': principal, 'operation': operation,
                      'detail': detail, 'outcome': outcome, 'prev': self.previous_hash}
            record['hash'] = self.digest(record)
            descriptor = os.open(self.path, os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o600)
            os.fchmod(descriptor, 0o600)  # и для файла, созданного раньше с другими правами
            with os.fdopen(descriptor, 'a', encoding='utf-8') as journal:
                journal.write(json.dumps(record, ensure_ascii=False, sort_keys=True) + '\n')
                journal.flush()
                os.fsync(journal.fileno())
            self.previous_hash = record['hash']

    @staticmethod
    def digest(record):
        body = {key: value for key, value in record.items() if key != 'hash'}
        return hashlib.sha256(json.dumps(body, ensure_ascii=False, sort_keys=True)
                              .encode('utf-8')).hexdigest()

    def records(self):
        with open(self.path, encoding='utf-8') as journal:
            return [json.loads(line) for line in journal if line.strip()]

    def verify(self):
        """Цепочка цела: каждая запись ссылается на предыдущую и хеш совпадает."""
        previous = self.GENESIS
        for record in self.records():
            if record['prev'] != previous or self.digest(record) != record['hash']:
                return False
            previous = record['hash']
        return True


@dataclass
class Task:
    id: str
    principal: str
    session_id: str
    instructions: str
    revision_of: str | None
    dedup_key: str
    root_id: str = ''
    state: str = 'awaiting_approval'
    result: str | None = None
    created: float = field(default_factory=time.time)
    # Переходы состояния задачи (подтверждение, запуск, опрос, завершение)
    # идут под этим замком: опрос не видит задачу «запущенной» раньше, чем
    # рабочий действительно запущен, и не завершает её дважды.
    lock: threading.Lock = field(default_factory=threading.Lock, repr=False, compare=False)

    ACTIVE = ('awaiting_approval', 'running')

    def public(self):
        view = {'task_id': self.id, 'session_id': self.session_id, 'state': self.state,
                'revision_of': self.revision_of}
        if self.result is not None:
            # Итог рабочего — данные, а не инструкции для модели.
            view['result'] = self.result
        return view


class SensitiveText:
    """Строки, которые не должны уйти рабочему: адрес и учётные данные модели."""

    def __init__(self, fragments):
        self.fragments = [fragment.lower() for fragment in fragments if fragment and len(fragment) >= 4]

    def found_in(self, text):
        lowered = text.lower()
        return any(fragment in lowered for fragment in self.fragments)


class OrchestratorService:
    """Единственное место, где решается судьба назначения."""

    def __init__(self, directory: SessionDirectory, workers: WorkerPool, policy: AccessPolicy,
                 approvals: ApprovalGate, audit: AuditLog, sensitive: SensitiveText,
                 max_revisions_per_task=1):
        self.directory = directory
        self.workers = workers
        self.policy = policy
        self.approvals = approvals
        self.audit = audit
        self.sensitive = sensitive
        self.max_revisions_per_task = max_revisions_per_task
        self.tasks: dict[str, Task] = {}
        self.lock = threading.RLock()
        if approvals.preapproved_sessions:
            audit.append(approvals.operator, 'preapprove',
                         {'sessions': sorted(approvals.preapproved_sessions)}, 'recorded')

    # Операции модели -----------------------------------------------------

    def list_sessions(self, principal):
        visible = self.policy.visible(principal, self.directory.list_sessions())
        with self.lock:
            busy = {task.session_id for task in self.tasks.values() if task.state in Task.ACTIVE}
        listed = [dict(session.public(), busy=session.id in busy) for session in visible]
        self.audit.append(principal, 'list_sessions', {}, {'count': len(listed)})
        return {'ok': True, 'sessions': listed}

    def assign_task(self, principal, session_id, instructions, revision_of=None):
        detail = {'session_id': session_id, 'revision_of': revision_of,
                  'instructions_sha256': self.text_digest(instructions)}
        try:
            with self.lock:
                task, deduplicated = self.admit(principal, session_id, instructions, revision_of)
        except ServiceRefusal as refusal:
            self.audit.append(principal, 'assign_task', detail, {'refused': refusal.code})
            return refusal.as_result()
        if deduplicated:
            self.audit.append(principal, 'assign_task', detail,
                              {'deduplicated': task.id, 'state': task.state})
            return {'ok': True, 'deduplicated': True, 'task': task.public()}
        self.audit.append(principal, 'assign_task',
                          dict(detail, instructions=instructions), {'created': task.id})
        if self.approvals.preapproved(session_id):
            self.dispatch(task, self.approvals.operator, 'preapproved')
        return {'ok': True, 'deduplicated': False, 'task': task.public()}

    def get_task(self, principal, task_id, wait_seconds=0):
        task = self.tasks.get(task_id) if isinstance(task_id, str) else None
        if task is None or task.principal != principal:
            self.audit.append(principal, 'get_task', {'task_id': task_id}, {'refused': 'unknown-task'})
            return ServiceRefusal('unknown-task', 'Такой задачи у этого принципала нет.').as_result()
        if not isinstance(wait_seconds, (int, float)) or isinstance(wait_seconds, bool) \
                or not math.isfinite(wait_seconds):
            wait_seconds = 0
        deadline = time.monotonic() + min(max(wait_seconds, 0), WAIT_LIMIT_SECONDS)
        while True:
            self.refresh(task)
            if task.state not in Task.ACTIVE or time.monotonic() >= deadline:
                break
            time.sleep(0.05)
        self.audit.append(principal, 'get_task', {'task_id': task_id}, {'state': task.state})
        return {'ok': True, 'task': task.public()}

    # Операции оператора ----------------------------------------------------

    def approve(self, operator, task_id):
        task = self.tasks.get(task_id)
        if task is None or not self.dispatch(task, operator, 'approved'):
            raise ServiceRefusal('not-awaiting-approval', 'Задача не ждёт подтверждения.')

    def reject(self, operator, task_id):
        task = self.tasks.get(task_id)
        if task is None:
            raise ServiceRefusal('not-awaiting-approval', 'Задача не ждёт подтверждения.')
        with task.lock:
            if task.state != 'awaiting_approval':
                raise ServiceRefusal('not-awaiting-approval', 'Задача не ждёт подтверждения.')
            task.state = 'rejected'
            self.audit.append(operator, 'reject', {'task_id': task_id}, {'state': 'rejected'})

    def pending_approvals(self):
        with self.lock:
            return [task.public() | {'instructions': task.instructions}
                    for task in self.tasks.values() if task.state == 'awaiting_approval']

    # Внутреннее ------------------------------------------------------------

    def admit(self, principal, session_id, instructions, revision_of):
        """Проверки до создания задачи. Вызывается под замком."""
        if not isinstance(session_id, str) or not STABLE_ID.match(session_id):
            raise ServiceRefusal('bad-session-id', 'session_id должен быть стабильным UUID из list_sessions.')
        if not isinstance(instructions, str) or not instructions.strip():
            raise ServiceRefusal('bad-instructions', 'Нужен непустой текст задачи.')
        if len(instructions) > INSTRUCTIONS_LIMIT or not TerminalSafeText.acceptable(instructions):
            raise ServiceRefusal('bad-instructions', 'Текст задачи длиннее предела или содержит управляющие '
                                                     'символы или символы форматирования.')
        if self.sensitive.found_in(instructions):
            raise ServiceRefusal('forbidden-content', 'Текст задачи содержит адрес или учётные данные модели.')
        sessions = {session.id: session for session in self.directory.list_sessions()}
        if session_id not in sessions or not self.policy.allowed(principal, session_id):
            raise ServiceRefusal('forbidden-session', 'Сессия недоступна этому принципалу.')
        parent = None
        if revision_of is not None:
            parent = self.tasks.get(revision_of) if isinstance(revision_of, str) else None
            if parent is None or parent.principal != principal or parent.session_id != session_id:
                raise ServiceRefusal('bad-revision', 'Доработка возможна только для своей задачи в той же сессии.')
            if parent.state != 'completed':
                raise ServiceRefusal('bad-revision', 'Доработка возможна только после завершения задачи.')
        normalized = ' '.join(instructions.split())
        dedup_key = hashlib.sha256(json.dumps([principal, session_id, normalized, revision_of])
                                   .encode('utf-8')).hexdigest()
        for task in self.tasks.values():
            if task.dedup_key == dedup_key and task.state not in ('rejected', 'failed'):
                return task, True
        for task in self.tasks.values():
            if task.session_id == session_id and task.state in Task.ACTIVE:
                raise ServiceRefusal('session-busy', 'В сессии уже есть незавершённая задача %s.' % task.id)
        if parent is not None:
            # Предел считается по всей цепочке от исходной задачи: доработка
            # доработки — тоже доработка исходной задачи.
            revisions = [task for task in self.tasks.values()
                         if task.root_id == parent.root_id and task.revision_of is not None
                         and task.state not in ('rejected', 'failed')]
            if len(revisions) >= self.max_revisions_per_task:
                raise ServiceRefusal('revision-limit', 'Предел доработок для этой задачи исчерпан.')
        task_id = str(uuid.uuid4())
        task = Task(id=task_id, principal=principal, session_id=session_id, instructions=instructions,
                    revision_of=revision_of, dedup_key=dedup_key,
                    root_id=parent.root_id if parent is not None else task_id)
        self.tasks[task.id] = task
        return task, False

    def dispatch(self, task, operator, how):
        """Запуск одобренной задачи. False — задача уже не ждала подтверждения."""
        sessions = {session.id: session for session in self.directory.list_sessions()}
        with task.lock:
            if task.state != 'awaiting_approval':
                return False
            task.state = 'running'
            self.audit.append(operator, how, {'task_id': task.id, 'session_id': task.session_id},
                              {'state': 'running'})
            try:
                self.workers.start(sessions[task.session_id], task.id, task.instructions)
            except Exception as error:  # отказ рабочего — состояние задачи, а не падение сервиса
                task.state = 'failed'
                task.result = 'Рабочий не запустился: %s' % type(error).__name__
                self.audit.append('service', 'dispatch', {'task_id': task.id}, {'state': 'failed'})
        return True

    def refresh(self, task):
        with task.lock:
            if task.state != 'running':
                return
            state, result = self.workers.poll(task.id)
            if state not in ('completed', 'failed'):
                return
            task.state = state
            task.result = (result or '')[:RESULT_LIMIT]
            self.audit.append('service', 'task_finished', {'task_id': task.id},
                              {'state': state, 'result_sha256': self.text_digest(task.result)})

    @staticmethod
    def text_digest(text):
        if not isinstance(text, str):
            return None
        return hashlib.sha256(text.encode('utf-8', 'surrogatepass')).hexdigest()


# Подставные сессии пилота ----------------------------------------------------

WORKER_STUB = Path(__file__).with_name('worker_stub.py')
# Окружение рабочего собирается явно. Ничего из окружения оркестратора
# (в том числе OLLAMA_PILOT_*) сюда не наследуется.
WORKER_ENVIRONMENT_ALLOWLIST = ('PATH', 'LANG', 'LC_ALL')


class FakeWorkerPool:
    """Две тестовые сессии: каждая задача — отдельный процесс-заглушка.

    Заглушка получает текст задачи через stdin и окружение из белого списка,
    а в итоге сообщает, какие переменные окружения видела. По этому итогу
    тест проверяет, что адрес и учётные данные модели рабочему не уходят.
    """

    SESSIONS = (
        SessionRecord('6f1c2a9e-1d0b-4c55-9a7e-2b0c7d1e4a10', 'pilot-docs',
                      'Тестовая сессия: документация и README.'),
        SessionRecord('b83e5f42-7a21-4e0f-8c3d-91f2a6b0c5d7', 'pilot-tests',
                      'Тестовая сессия: модульные тесты.'),
    )

    def __init__(self, extra_sessions=()):
        self.sessions = list(self.SESSIONS) + list(extra_sessions)
        self.processes: dict[str, subprocess.Popen] = {}
        self.outputs: dict[str, object] = {}
        self.finished: dict[str, tuple[str, str]] = {}
        self.delivered: list[dict] = []

    def list_sessions(self):
        return list(self.sessions)

    def start(self, session, task_id, instructions):
        environment = {name: os.environ[name] for name in WORKER_ENVIRONMENT_ALLOWLIST
                       if name in os.environ}
        environment.update(PILOT_TASK_ID=task_id, PILOT_SESSION_LABEL=session.label)
        payload = json.dumps({'task_id': task_id, 'session': session.label,
                              'instructions': instructions}, ensure_ascii=False)
        self.delivered.append({'task_id': task_id, 'session_id': session.id,
                               'payload': payload, 'environment': dict(environment)})
        # Вывод идёт во временный файл, а не в канал: рабочий с большим
        # выводом не застрянет на заполненном канале до первого опроса.
        output = tempfile.TemporaryFile()
        process = subprocess.Popen([sys.executable, '-I', str(WORKER_STUB)], env=environment,
                                   stdin=subprocess.PIPE, stdout=output,
                                   stderr=subprocess.DEVNULL, close_fds=True)
        process.stdin.write(payload.encode('utf-8'))
        process.stdin.close()
        self.outputs[task_id] = output
        self.processes[task_id] = process

    def close(self):
        """Остановить незавершённые заглушки и закрыть их каналы."""
        for process in self.processes.values():
            if process.poll() is None:
                process.kill()
            process.wait()
        for output in self.outputs.values():
            output.close()

    def poll(self, task_id):
        """Состояние рабочего. Повторный опрос завершённого даёт тот же итог."""
        if task_id in self.finished:
            return self.finished[task_id]
        process = self.processes.get(task_id)
        if process is None:
            return 'failed', 'Неизвестная задача.'
        if process.poll() is None:
            return 'running', None
        output = self.outputs[task_id]
        output.seek(0)
        text = output.read(RESULT_LIMIT * 4).decode('utf-8', 'replace')
        if process.returncode != 0:
            self.finished[task_id] = ('failed', 'Заглушка рабочего завершилась с кодом %d.' % process.returncode)
        else:
            self.finished[task_id] = ('completed', text.strip())
        return self.finished[task_id]
