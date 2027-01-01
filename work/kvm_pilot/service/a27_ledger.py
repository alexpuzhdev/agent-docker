"""Одна выдача на частный экземпляр службы. У клиента нет параметра пути или команды."""

from contextlib import contextmanager
import fcntl
import os
import re
import secrets

import a27_policy as policy
import pilot_host
from pilot_lab import JOURNAL, persist, private, session
from pilot_loader import preflight, same_directory, stage, stamp
from pilot_spec import Denied, canonical, opened, record, require, sha, small_file

SLOT = 'a27-service'
OWNER = 'fixture-authority.json'
BURN = 'assigned.json'
ARMED = 'armed.json'
WITHDRAW = 'withdrawn.json'
STOP = 'closed.json'
RESULT = 'observed.json'
NAMES = {JOURNAL, OWNER, BURN, ARMED, WITHDRAW, STOP, RESULT}


@contextmanager
def lease(root):
    # Единственный контроллер. Отзыв берёт короткую блокировку на ДРУГОМ дескрипторе.
    try:
        fcntl.flock(root, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        raise Denied('controller_busy') from None
    try:
        yield
    finally:
        fcntl.flock(root, fcntl.LOCK_UN)


@contextmanager
def storage(directory, create=False):
    with stage(directory) as (path, root):
        require(pilot_host.unprivileged(), 'unprivileged_required')
        if create:
            preflight(path, root)
        with session(path / SLOT, create) as fd:
            book = Ledger(path, root, fd)
            if create:
                with lease(root):
                    book.enroll()
            book.identify()
            yield book


class Ledger:
    def __init__(self, path, root, fd):
        self.path, self.root, self.fd = path, root, fd
        self.grant = None

    def slot(self):
        same_directory(self.path, self.root)
        same_directory(self.path / SLOT, self.fd)
        root, slot = os.fstat(self.root), os.fstat(self.fd)
        return policy.digest([root.st_dev, root.st_ino, slot.st_dev, slot.st_ino])

    def once(self, name, body):
        require(name in NAMES - {JOURNAL}, 'invalid_record')
        raw = canonical(dict(body=body, sha256=policy.digest(body))) + b'\n'
        require(len(raw) <= 8192, 'record_too_large')
        # Даже частичный файл означает занятый слот. Переписывать или игнорировать его нельзя.
        flags = os.O_CREAT | os.O_EXCL | os.O_WRONLY | os.O_CLOEXEC | os.O_NOFOLLOW
        with os.fdopen(os.open(name, flags, 0o400, dir_fd=self.fd), 'wb') as stream:
            stream.write(raw)
            stream.flush()
            os.fsync(stream.fileno())
        os.fsync(self.fd)

    def read(self, name):
        require(name in NAMES, 'invalid_record')
        with opened(name, parent=self.fd) as source:
            private(source, 0o600 if name == JOURNAL else 0o400)
            raw = small_file(source, 8192, 'invalid_record')
        value = record(raw)
        require(canonical(value) + b'\n' == raw, 'invalid_record')
        if name == JOURNAL:
            checksum = value.pop('receipt_sha256', None)
            require(checksum == sha(canonical(value)), 'invalid_receipt')
            return value
        require(set(value) == {'body', 'sha256'} and value['sha256'] == policy.digest(value['body'])
                and type(value['body']) is dict, 'invalid_record')
        return value['body']

    def present(self, name):
        try:
            os.stat(name, dir_fd=self.fd, follow_symlinks=False)
        except FileNotFoundError:
            return False
        return True

    def enroll(self):
        _, stage_id = preflight(self.path, self.root)
        self.grant = policy.enrollment(secrets.token_hex(16), policy.principal(), pilot_host.boot(),
                                       stage_id, self.slot(), *stamp())
        self.once(OWNER, self.grant)
        self.save('offered')

    def identify(self):
        grant = self.read(OWNER)
        require(grant['scope'] == policy.SCOPE and grant['slot'] == self.slot(), 'wrong_service')
        require(type(grant['instance']) is str and re.fullmatch('ins_[0-9a-f]{32}', grant['instance'])
                and grant['assignment'] == 'job_' + grant['instance'][4:], 'wrong_assignment')
        policy.exact(grant['operator'], policy.principal(), 'wrong_operator')
        if self.grant is not None:
            policy.exact(grant, self.grant, 'authority_changed')
        self.grant = grant

    def authorized(self, card=None, approval=None):
        """Полная повторная проверка перед стартом, передачей сектора и каждой выдачей."""
        self.identify()
        with os.scandir(self.fd) as entries:
            for item in entries:
                require(item.name != WITHDRAW, 'withdrawn')
                require(item.name in NAMES, 'foreign_residue')
        image, stage_id = preflight(self.path, self.root)
        g = self.grant
        current = policy.enrollment(g['instance'][4:], policy.principal(), pilot_host.boot(),
                                    stage_id, self.slot(), g['issued_at'], g['boot_ns'])
        policy.exact(g, current, 'authority_changed')
        now, tick = stamp()
        policy.live(g, card, now, tick)
        if approval is not None:
            require(approval['at'] <= now and approval['boot_ns'] <= tick, 'clock_rollback')
        return image

    def save(self, state, card=None, approval=None, proof=None):
        data = dict(assignment=self.grant['assignment'], authority=policy.digest(self.grant),
                    state=state, card=card, approval=approval, proof=proof)
        persist(self.fd, data)
        return data

    def load(self):
        data = self.read(JOURNAL)
        require(set(data) == {'assignment', 'authority', 'state', 'card', 'approval', 'proof'}
                and data['assignment'] == self.grant['assignment']
                and data['authority'] == policy.digest(self.grant)
                and data['state'] in ('offered', 'waiting', 'rejected', 'abandoned', 'unknown', 'verified'),
                'invalid_receipt')
        return data

    def guard(self, expected):
        policy.exact(self.load(), expected, 'receipt_changed')
        return self.authorized(expected['card'], expected['approval'])

    def withdraw(self):
        self.identify()
        marker = dict(assignment=self.grant['assignment'], authority=policy.digest(self.grant))
        if not self.present(WITHDRAW):
            self.once(WITHDRAW, marker)
        policy.exact(self.read(WITHDRAW), marker, 'invalid_withdrawal')
        os.fsync(self.fd)
        return dict(state='withdraw_requested', stopped=None, retry=False,
                    assignment=marker['assignment'])
