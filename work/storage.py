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
                return hashlib.sha256(token).digest()
    except OSError:
        pass
    raise Refusal('forbidden')


@contextmanager
def transaction(root, fd):
    folder = root.lstat()
    require(stat.S_ISDIR(folder.st_mode) and folder.st_uid == os.geteuid()
            and stat.S_IMODE(folder.st_mode) == 0o700, 'unavailable')
    token_hash = credential(root, fd)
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
        # Во время ожидания записи владелец мог отозвать доступ.
        require(token_hash == credential(root, fd), 'forbidden')
        require(db.execute('PRAGMA user_version').fetchone()[0] == SCHEMA_VERSION, 'unavailable')
        customer = db.execute('SELECT subject FROM customers WHERE token_hash=?', (token_hash,)).fetchone()
        require(customer is not None, 'forbidden')
        yield db, customer['subject']
