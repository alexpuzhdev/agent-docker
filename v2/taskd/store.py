"""Состояние сервиса задач на хосте: SQLite, переходы и аудит в одной транзакции.

Файл — .v2-state/orchestrator/tasks.db (0600, каталог 0700), в ВМ не
монтируется. Пишут в него три участника, каждый в своём процессе или потоке:
модельный цикл (start_task), оператор (approve/reject/cancel/resolve) и
исполнитель (доставка, опрос). Поэтому каждое изменение — короткая
транзакция BEGIN IMMEDIATE со сменой состояния «если оно всё ещё X»: два
участника не могут одновременно перевести задачу из одного состояния.

Аудит — таблица в той же базе с цепочкой хешей (как AuditLog пилота): запись
о решении фиксируется той же транзакцией, что и само решение, поэтому сбой
не оставляет решения без записи и записи без решения. Тексты поручений и
отчётов в аудит не попадают — только sha256 и длины.
"""

import contextlib
import hashlib
import json
import os
import sqlite3
import time
from pathlib import Path
from typing import Any

GENESIS = '0' * 64

SCHEMA = """
CREATE TABLE IF NOT EXISTS sessions (
    session_id   TEXT PRIMARY KEY,
    vm           TEXT NOT NULL,
    name         TEXT NOT NULL,
    conversation TEXT NOT NULL,
    label        TEXT NOT NULL,
    project      TEXT NOT NULL,
    principal    TEXT NOT NULL,
    status       TEXT NOT NULL,
    hook_state   TEXT,
    hook_at      REAL,
    checked_at   REAL,
    created      REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS tasks (
    task_id           TEXT PRIMARY KEY,
    principal         TEXT NOT NULL,
    request_id        TEXT NOT NULL,
    session_id        TEXT NOT NULL REFERENCES sessions(session_id),
    creates_session   INTEGER NOT NULL,
    revision_of       TEXT,
    root_id           TEXT NOT NULL,
    instructions      TEXT NOT NULL,
    instructions_sha  TEXT NOT NULL,
    state             TEXT NOT NULL,
    attention         TEXT,
    reason            TEXT,
    nonce             TEXT,
    attempts          INTEGER NOT NULL DEFAULT 0,
    not_after         REAL,
    deadline_minutes  INTEGER NOT NULL,
    deadline_at       REAL,
    report            TEXT,
    report_sha        TEXT,
    created           REAL NOT NULL,
    updated           REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS transitions (
    task_id  TEXT NOT NULL,
    at       REAL NOT NULL,
    state    TEXT NOT NULL,
    actor    TEXT NOT NULL,
    reason   TEXT
);
CREATE TABLE IF NOT EXISTS requests (
    principal  TEXT NOT NULL,
    request_id TEXT NOT NULL,
    body_sha   TEXT NOT NULL,
    task_id    TEXT NOT NULL,
    PRIMARY KEY (principal, request_id)
);
CREATE TABLE IF NOT EXISTS audit (
    seq       INTEGER PRIMARY KEY,
    at        REAL NOT NULL,
    principal TEXT NOT NULL,
    operation TEXT NOT NULL,
    detail    TEXT NOT NULL,
    outcome   TEXT NOT NULL,
    prev      TEXT NOT NULL,
    hash      TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS tasks_state ON tasks(state);
CREATE INDEX IF NOT EXISTS tasks_session ON tasks(session_id);
CREATE INDEX IF NOT EXISTS sessions_vm_status_project ON sessions(vm, status, principal, project);
CREATE INDEX IF NOT EXISTS sessions_idle_project ON sessions(principal, vm, project)
    WHERE status = 'live' AND hook_state = 'idle';
"""


class Conflict(Exception):
    """Состояние уже сменил другой участник: решение не применено."""


class TaskStore:
    def __init__(self, path, clock=time.time):
        self.path = Path(path)
        self.clock = clock
        self.path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        os.chmod(self.path.parent, 0o700)
        descriptor = os.open(self.path, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600)
        os.fchmod(descriptor, 0o600)
        os.close(descriptor)
        connection = self.connect()
        try:
            # executescript сам завершает транзакцию, поэтому схема — вне transaction().
            connection.executescript(SCHEMA)
        finally:
            connection.close()

    def connect(self):
        connection = sqlite3.connect(self.path, timeout=10, isolation_level=None)
        connection.row_factory = sqlite3.Row
        connection.execute('PRAGMA journal_mode=WAL')
        connection.execute('PRAGMA synchronous=FULL')
        connection.execute('PRAGMA foreign_keys=ON')
        return connection

    @contextlib.contextmanager
    def transaction(self):
        connection = self.connect()
        try:
            connection.execute('BEGIN IMMEDIATE')
            yield connection
            connection.execute('COMMIT')
        except BaseException:
            if connection.in_transaction:
                connection.execute('ROLLBACK')
            raise
        finally:
            connection.close()

    @contextlib.contextmanager
    def reading(self):
        connection = self.connect()
        try:
            yield connection
        finally:
            connection.close()

    # Чтение ---------------------------------------------------------------

    def task(self, task_id, connection=None):
        return self.one('SELECT * FROM tasks WHERE task_id = ?', (task_id,), connection)

    def session(self, session_id, connection=None):
        return self.one('SELECT * FROM sessions WHERE session_id = ?', (session_id,), connection)

    def one(self, query, parameters, connection=None):
        if connection is not None:
            row = connection.execute(query, parameters).fetchone()
            return dict(row) if row else None
        with self.reading() as own:
            row = own.execute(query, parameters).fetchone()
            return dict(row) if row else None

    def all(self, query, parameters=(), connection=None):
        if connection is not None:
            return [dict(row) for row in connection.execute(query, parameters)]
        with self.reading() as own:
            return [dict(row) for row in own.execute(query, parameters)]

    def timeline(self, task_id, connection=None):
        return self.all('SELECT at, state, actor, reason FROM transitions WHERE task_id = ? ORDER BY rowid',
                        (task_id,), connection)

    # Изменение ------------------------------------------------------------

    def move(self, connection, task_id, expected, state, actor, reason=None, **fields):
        """Переход «если задача всё ещё в одном из expected»; иначе Conflict."""
        expected = (expected,) if isinstance(expected, str) else tuple(expected)
        now = self.clock()
        assignments = ', '.join(['state = ?', 'updated = ?'] + ['%s = ?' % name for name in fields])
        cursor = connection.execute(
            'UPDATE tasks SET %s WHERE task_id = ? AND state IN (%s)' % (assignments, ','.join('?' * len(expected))),
            (state, now, *fields.values(), task_id, *expected))
        if cursor.rowcount != 1:
            raise Conflict(task_id)
        connection.execute('INSERT INTO transitions (task_id, at, state, actor, reason) VALUES (?, ?, ?, ?, ?)',
                           (task_id, now, state, actor, reason))

    def update(self, connection, task_id, **fields):
        assignments = ', '.join(['updated = ?'] + ['%s = ?' % name for name in fields])
        connection.execute('UPDATE tasks SET %s WHERE task_id = ?' % assignments,
                           (self.clock(), *fields.values(), task_id))

    def update_session(self, connection, session_id, **fields):
        assignments = ', '.join('%s = ?' % name for name in fields)
        connection.execute('UPDATE sessions SET %s WHERE session_id = ?' % assignments,
                           (*fields.values(), session_id))

    def audit(self, connection, principal, operation, detail, outcome):
        last = connection.execute('SELECT seq, hash FROM audit ORDER BY seq DESC LIMIT 1').fetchone()
        record = {'seq': (last['seq'] + 1) if last else 1, 'at': round(self.clock(), 3),
                  'principal': principal, 'operation': operation, 'detail': detail, 'outcome': outcome,
                  'prev': last['hash'] if last else GENESIS}
        record['hash'] = self.digest(record)
        connection.execute('INSERT INTO audit (seq, at, principal, operation, detail, outcome, prev, hash) '
                           'VALUES (?, ?, ?, ?, ?, ?, ?, ?)',
                           (record['seq'], record['at'], principal, operation,
                            json.dumps(detail, ensure_ascii=False, sort_keys=True),
                            json.dumps(outcome, ensure_ascii=False, sort_keys=True), record['prev'], record['hash']))

    # Запросы сервиса, исполнителя и моста -------------------------------------
    #
    # Весь SQL сервиса задач — здесь. Методы с connection работают внутри
    # транзакции вызывающего (границы транзакций задаёт сервис), без него —
    # отдельным чтением.

    @staticmethod
    def placeholders(values):
        return ','.join('?' * len(values))

    def active_task(self, session_id, states, connection=None, latest=False):
        """Задача сессии в одном из states (latest — самая новая) или None."""
        order = ' ORDER BY created DESC LIMIT 1' if latest else ''
        return self.one('SELECT task_id FROM tasks WHERE session_id = ? AND state IN (%s)%s'
                        % (self.placeholders(states), order), (session_id, *states), connection)

    def request(self, principal, request_id, connection=None):
        """Запись ключа повтора принципала или None."""
        return self.one('SELECT * FROM requests WHERE principal = ? AND request_id = ?',
                        (principal, request_id), connection)

    def add_request(self, connection, principal, request_id, body_sha, task_id):
        connection.execute('INSERT INTO requests VALUES (?, ?, ?, ?)', (principal, request_id, body_sha, task_id))

    def same_active_task(self, principal, session_id, instructions_sha, revision_of, states, connection=None):
        """Активная задача с тем же поручением в той же сессии (повтор назначения) или None."""
        return self.one('SELECT * FROM tasks WHERE principal = ? AND session_id = ? AND instructions_sha = ? '
                        "AND COALESCE(revision_of, '') = ? AND state IN (%s)" % self.placeholders(states),
                        (principal, session_id, instructions_sha, revision_of or '', *states), connection)

    def add_session(self, connection, session, principal, status, created):
        connection.execute(
            'INSERT INTO sessions (session_id, vm, name, conversation, label, project, principal, status, '
            'created) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)',
            (session['session_id'], session['vm'], session['name'], session['conversation'],
             session['label'], session['project'], principal, status, created))

    def add_task(self, connection, task_id, principal, request_id, session_id, creates_session, revision_of,
                 root_id, instructions, instructions_sha, state, deadline_minutes, now):
        connection.execute(
            'INSERT INTO tasks (task_id, principal, request_id, session_id, creates_session, revision_of, '
            'root_id, instructions, instructions_sha, state, deadline_minutes, created, updated) '
            'VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)',
            (task_id, principal, request_id, session_id, int(creates_session), revision_of, root_id,
             instructions, instructions_sha, state, deadline_minutes, now, now))

    def add_transition(self, connection, task_id, at, state, actor, reason=None):
        connection.execute('INSERT INTO transitions VALUES (?, ?, ?, ?, ?)', (task_id, at, state, actor, reason))

    def revision_count(self, root_id, connection=None):
        """Сколько доработок у задачи с этим корнем."""
        return self.one('SELECT COUNT(*) AS n FROM tasks WHERE root_id = ? AND revision_of IS NOT NULL',
                        (root_id,), connection)['n']

    def free_session(self, connection: sqlite3.Connection, principal: str, vm: str, project: str,
                     label: str, active: tuple[str, ...]) -> dict[str, Any] | None:
        """Сначала свободная сессия с указанным именем, затем самая старая."""
        query = """
            SELECT s.* FROM sessions AS s
            WHERE s.principal = ? AND s.vm = ? AND s.project = ?
              AND s.status = 'live' AND s.hook_state = 'idle'
              AND NOT EXISTS (
                  SELECT 1 FROM tasks AS t
                  WHERE t.session_id = s.session_id AND t.state IN ({states})
              )
            ORDER BY (s.label = ?) DESC, s.created, s.session_id
            LIMIT 1
        """
        return self.one(query.format(states=self.placeholders(active)), (principal, vm, project, *active, label),
                        connection)

    def has_project_sessions(self, principal: str, vm: str, project: str, statuses: tuple[str, ...]) -> bool:
        query = ('SELECT 1 FROM sessions WHERE principal = ? AND vm = ? AND project = ? '
                 f'AND status IN ({self.placeholders(statuses)}) LIMIT 1')
        return self.one(query, (principal, vm, project, *statuses)) is not None

    def principal_sessions(self, principal, vm, statuses, connection=None):
        """Сессии принципала в ВМ с этими статусами, по времени создания."""
        return self.all('SELECT * FROM sessions WHERE principal = ? AND vm = ? AND status IN (%s) '
                        'ORDER BY created' % self.placeholders(statuses), (principal, vm, *statuses), connection)

    def pending_tasks(self):
        """Задачи, ждущие оператора: подтверждения или разбора."""
        return self.all("SELECT task_id, principal, session_id, revision_of, state, attention, created "
                        "FROM tasks WHERE state IN ('awaiting_approval', 'needs_attention') ORDER BY created")

    def tasks_in_state(self, state, vm=None):
        """Задачи в состоянии state (только ВМ vm, если задана), по времени создания."""
        if vm is None:
            return self.all('SELECT * FROM tasks WHERE state = ? ORDER BY created', (state,))
        return self.all('SELECT tasks.* FROM tasks JOIN sessions USING (session_id) '
                        'WHERE tasks.state = ? AND sessions.vm = ? ORDER BY tasks.created', (state, vm))

    def audit_count(self, operation, task_id):
        """Сколько записей аудита operation по задаче task_id."""
        return self.one("SELECT COUNT(*) AS n FROM audit WHERE operation = ? "
                        "AND json_extract(detail, '$.task_id') = ?", (operation, task_id))['n']

    def sessions_in_status(self, statuses: tuple[str, ...], vm: str | None = None) -> list[dict[str, Any]]:
        """Сессии с этими статусами, по времени создания."""
        query = f'SELECT * FROM sessions WHERE status IN ({self.placeholders(statuses)})'
        if vm is not None:
            return self.all(query + ' AND vm = ? ORDER BY created', (*statuses, vm))
        return self.all(query + ' ORDER BY created', statuses)

    def recent_tasks(self, principal, limit):
        """Последние задачи принципала с именем и ВМ сессии."""
        return self.all('SELECT tasks.task_id, tasks.state, tasks.created, sessions.label, sessions.vm '
                        'FROM tasks JOIN sessions USING (session_id) WHERE tasks.principal = ? '
                        'ORDER BY tasks.created DESC LIMIT ?', (principal, limit))

    def vms_with_tasks(self, principal, states):
        """ВМ, где у принципала есть задачи в этих состояниях."""
        rows = self.all('SELECT DISTINCT sessions.vm FROM tasks JOIN sessions USING (session_id) '
                        'WHERE tasks.principal = ? AND tasks.state IN (%s)' % self.placeholders(states),
                        (principal, *states))
        return [row['vm'] for row in rows if row['vm']]

    def session_overview(self):
        """Сессии для оператора: без разговора и принципала."""
        return self.all('SELECT session_id, label, project, status, hook_state, checked_at FROM sessions '
                        'ORDER BY created')

    def task_overview(self, excluded):
        """Задачи кроме excluded: id, состояние, доработка, сессия (итог стенда)."""
        return self.all('SELECT task_id, state, revision_of, session_id FROM tasks '
                        'WHERE task_id != ? ORDER BY created', (excluded,))

    def session_labels(self):
        """Сессии: id, имя, статус (итог стенда)."""
        return self.all('SELECT session_id, label, status FROM sessions ORDER BY created')

    # Аудит ----------------------------------------------------------------

    @staticmethod
    def digest(record):
        body = {key: record[key] for key in ('seq', 'at', 'principal', 'operation', 'detail', 'outcome', 'prev')}
        return hashlib.sha256(json.dumps(body, ensure_ascii=False, sort_keys=True).encode('utf-8')).hexdigest()

    def audit_records(self):
        records = self.all('SELECT * FROM audit ORDER BY seq')
        for record in records:
            record['detail'] = json.loads(record['detail'])
            record['outcome'] = json.loads(record['outcome'])
        return records

    def verify_audit(self):
        """Цепочка цела: номера подряд, каждая запись ссылается на предыдущую, хеши верны."""
        previous, expected_seq = GENESIS, 1
        for record in self.audit_records():
            if record['seq'] != expected_seq or record['prev'] != previous or self.digest(record) != record['hash']:
                return False
            previous, expected_seq = record['hash'], expected_seq + 1
        return True
