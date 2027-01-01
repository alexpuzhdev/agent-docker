"""Частное состояние синтетического стенда. Существующие базы Atrice не используются."""

import hashlib
import os
from contextlib import closing, contextmanager
import secrets
import sqlite3
import stat

from contract import MAX_INT, Refusal, require

DATABASE = 'atrice-work.db'
MAGIC = b'AW01'
SCHEMA_VERSION = 1
LIFECYCLE_VERSION = 2
FIXTURES = {'customer-a.cap': ('sample', 'shared'), 'customer-b.cap': ('other', 'shared')}
SCHEMA = """
CREATE TABLE identity (
    singleton INTEGER PRIMARY KEY CHECK (singleton = 1),
    instance TEXT NOT NULL, epoch INTEGER NOT NULL
);
CREATE TABLE customers (subject TEXT PRIMARY KEY, token_hash BLOB UNIQUE NOT NULL);
CREATE TABLE targets (
    subject TEXT NOT NULL REFERENCES customers, alias TEXT NOT NULL,
    revision TEXT NOT NULL, policy_rev TEXT NOT NULL, max_runtime_s INTEGER NOT NULL,
    PRIMARY KEY (subject, alias)
);
CREATE TABLE projections (
    ref TEXT PRIMARY KEY, subject TEXT NOT NULL REFERENCES customers,
    digest TEXT NOT NULL, expires_at INTEGER NOT NULL
);
CREATE INDEX pending ON projections(subject, expires_at);
-- Одна строка одновременно представляет задачу и квитанцию. Ключ не храним в открытом виде.
CREATE TABLE tasks (
    subject TEXT NOT NULL REFERENCES customers, key_hash BLOB NOT NULL, digest TEXT NOT NULL,
    task TEXT UNIQUE NOT NULL, epoch INTEGER NOT NULL, alias TEXT NOT NULL,
    revision TEXT NOT NULL, policy_rev TEXT NOT NULL, fixture TEXT NOT NULL,
    runtime_s INTEGER NOT NULL, accepted_at INTEGER NOT NULL,
    PRIMARY KEY (subject, key_hash)
);
"""


def opaque(prefix):
    return prefix + '_' + secrets.token_hex(16)


def initialize(root):
    """Вызывается доверенным владельцем один раз, вне протокола заказчика."""
    root.mkdir(mode=0o700)  # Даже при потере базы не переинициализируем каталог.
    with closing(sqlite3.connect(root / DATABASE)) as db, db:
        db.execute('PRAGMA application_id = %d' % int.from_bytes(MAGIC, 'big'))
        db.execute('PRAGMA user_version = %d' % SCHEMA_VERSION)
        db.execute('PRAGMA foreign_keys = ON')
        db.executescript(SCHEMA)
        db.execute('INSERT INTO identity VALUES (1, ?, ?)', (opaque('ins'), secrets.randbelow(MAX_INT) + 1))
        for name, aliases in FIXTURES.items():
            subject, token = opaque('cus'), secrets.token_bytes(32)
            with (root / name).open('xb') as file:
                file.write(token)
            db.execute('INSERT INTO customers VALUES (?, ?)', (subject, hashlib.sha256(token).digest()))
            for alias in aliases:
                db.execute('INSERT INTO targets VALUES (?, ?, ?, ?, ?)', (subject, alias, 'r1', 'p1', 5))


def private_file(info):
    return (stat.S_ISREG(info.st_mode) and info.st_uid == os.geteuid()
            and stat.S_IMODE(info.st_mode) == 0o600 and info.st_nlink == 1)


def credential(root, fd):
    """Сверяем открытый дескриптор со стендом при каждом вызове, до чтения байтов."""
    try:
        opened = os.fstat(fd)
        require(private_file(opened) and opened.st_size == 32, 'forbidden')
        for name in FIXTURES:
            try:
                info = (root / name).lstat()
            except FileNotFoundError:
                continue
            if os.path.samestat(opened, info):
                token = os.pread(fd, 32, 0)
                require(len(token) == 32, 'forbidden')
                return name, hashlib.sha256(token).digest()
    except OSError:
        pass
    raise Refusal('forbidden')


def check_root(root):
    folder = root.lstat()
    require(stat.S_ISDIR(folder.st_mode) and folder.st_uid == os.geteuid()
            and stat.S_IMODE(folder.st_mode) == 0o700, 'unavailable')


@contextmanager
def locked(root):
    check_root(root)
    path = root / DATABASE
    require(private_file(path.lstat()), 'unavailable')
    with path.open('rb') as file:
        file.seek(68)  # SQLite application_id
        require(file.read(4) == MAGIC, 'unavailable')
    with closing(sqlite3.connect(path.as_uri() + '?mode=rw', uri=True, timeout=1.0)) as db, db:
        db.row_factory = sqlite3.Row
        db.execute('PRAGMA trusted_schema = OFF')
        db.execute('PRAGMA foreign_keys = ON')
        db.execute('PRAGMA synchronous = EXTRA')
        db.execute('BEGIN IMMEDIATE')
        schema = db.execute('PRAGMA user_version').fetchone()[0]
        require(schema in (SCHEMA_VERSION, LIFECYCLE_VERSION), 'unavailable')
        if schema == LIFECYCLE_VERSION:
            db.execute('SELECT extension FROM tasks, work_jobs, work_cancels LIMIT 0')
        yield db


@contextmanager
def transaction(root, fd):
    check_root(root)
    access = credential(root, fd)
    with locked(root) as db:
        # Во время ожидания записи владелец мог отозвать доступ.
        require(access == credential(root, fd), 'forbidden')
        customer = db.execute('SELECT subject FROM customers WHERE token_hash=?', (access[1],)).fetchone()
        require(customer is not None, 'forbidden')
        yield db, customer['subject'], access


def check_issued_access(root, job):
    """Владелец повторно проверяет ровно ту выдачу, с которой принято поручение."""
    require(job['slot'] in FIXTURES, 'forbidden')
    try:
        fd = os.open(root / job['slot'], os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        try:
            require(credential(root, fd) == (job['slot'], job['auth']), 'forbidden')
        finally:
            os.close(fd)
    except OSError:
        raise Refusal('forbidden') from None


def extended(db):
    return db.execute('PRAGMA user_version').fetchone()[0] == LIFECYCLE_VERSION


def enable_lifecycle(db):
    """Первый расширенный submit. Все DDL вместе с задачей, без executescript и его COMMIT."""
    if extended(db):
        return
    db.execute('ALTER TABLE tasks ADD COLUMN extension TEXT')
    db.execute("""CREATE TABLE work_jobs (
        task TEXT PRIMARY KEY REFERENCES tasks(task), subject TEXT NOT NULL REFERENCES customers,
        instance TEXT NOT NULL, slot TEXT NOT NULL, auth BLOB NOT NULL,
        assignment TEXT NOT NULL, generation INTEGER NOT NULL, fence INTEGER NOT NULL,
        current_generation INTEGER NOT NULL, current_fence INTEGER NOT NULL,
        snapshot_ref TEXT UNIQUE NOT NULL, expires_at INTEGER NOT NULL,
        state TEXT NOT NULL, version INTEGER NOT NULL, changed_at INTEGER NOT NULL,
        effect TEXT NOT NULL DEFAULT 'not_started', outcome TEXT, stopped_at INTEGER,
        decision TEXT, decided_at INTEGER, decision_binding TEXT,
        delivery TEXT UNIQUE, sent_at INTEGER, delivered_at INTEGER, run_before INTEGER,
        report TEXT, stop_proof TEXT, UNIQUE(subject, assignment)
    )""")
    db.execute("""CREATE TABLE work_cancels (
        subject TEXT NOT NULL REFERENCES customers, key_hash BLOB NOT NULL, digest TEXT NOT NULL,
        task TEXT UNIQUE NOT NULL REFERENCES work_jobs, version INTEGER NOT NULL,
        disposition TEXT NOT NULL, at INTEGER NOT NULL, PRIMARY KEY(subject, key_hash)
    )""")
    db.execute('PRAGMA user_version = %d' % LIFECYCLE_VERSION)
