"""Одноразовая репетиция. Каталог попытки нельзя использовать для повтора."""

from contextlib import contextmanager
import os
from pathlib import Path
import re
import secrets
import stat
import subprocess
import sys
import tempfile
import time

from pilot_review import DECISION_S, decide, terminal
from pilot_spec import HERE, canonical, opened, original, plan, project, record, require, sha, small_file, verify

WORKER_S = 5
VALID_S = DECISION_S + WORKER_S + 5
JOURNAL = 'trial.json'


def private(fd, mode):
    meta = os.fstat(fd)
    require(meta.st_uid == os.geteuid() and stat.S_IMODE(meta.st_mode) == mode, 'private_state_required')


@contextmanager
def session(path, create):
    path = Path(path).absolute()
    require(path == path.resolve() and not path.is_relative_to(HERE.parents[1])
            and path.name not in ('', '.', '..'), 'private_state_required')
    with opened(path.parent, directory=True) as parent:
        private(parent, 0o700)
        if create:
            os.mkdir(path.name, 0o700, dir_fd=parent)
            os.fsync(parent)
        with opened(path.name, parent=parent, directory=True) as fd:
            private(fd, 0o700)
            yield fd


def persist(fd, data):
    raw = canonical(dict(data, receipt_sha256=sha(canonical(data)))) + b'\n'
    require(len(raw) <= 4096, 'invalid_receipt')
    flags = os.O_WRONLY | os.O_CLOEXEC | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW
    with os.fdopen(os.open('pending', flags, 0o600, dir_fd=fd), 'wb') as file:
        file.write(raw)
        file.flush()
        os.fsync(file.fileno())
    os.replace('pending', JOURNAL, src_dir_fd=fd, dst_dir_fd=fd)
    os.fsync(fd)


def identity(trial, issued):
    with opened(HERE / 'sealed_fixture.py') as fd:
        worker = small_file(fd, 16384, 'invalid_worker')
    return dict(scope='atrice.local.rehearsal/1', trial=trial, issued_at=issued,
                expires_at=issued + VALID_S, plan_sha256=plan()['plan_sha256'],
                worker_sha256=sha(worker),
                worker_wall_s=WORKER_S, execution='local-seccomp', publish=False)


def snapshot(fd):
    with opened(JOURNAL, parent=fd) as file:
        private(file, 0o600)
        data = record(small_file(file, 4096, 'invalid_receipt'))
    checksum = data.pop('receipt_sha256', None)
    require(checksum == sha(canonical(data)) and
            data.keys() == {'card', 'state', 'at', 'approved_at', 'report'}, 'invalid_receipt')
    card, state, at, approved = (data[k] for k in ('card', 'state', 'at', 'approved_at'))
    require(type(card) is dict and type(card.get('trial')) is str
            and re.fullmatch('lab_[0-9a-f]{32}', card['trial']) and type(card.get('issued_at')) is int
            and canonical(identity(card['trial'], card['issued_at'])) == canonical(card), 'invalid_receipt')
    require(state in ('waiting', 'rejected', 'unknown', 'verified') and type(at) is int and
            0 < card['issued_at'] <= at < card['expires_at'], 'invalid_receipt')
    if state in ('unknown', 'verified'):
        require(type(approved) is int and card['issued_at'] <= approved <= at
                and approved < card['issued_at'] + DECISION_S, 'invalid_receipt')
    else:
        require(approved is None, 'invalid_receipt')
    with os.scandir(fd) as entries:
        residue = any(entry.name != JOURNAL for entry in entries)
    result = dict(scope=card['scope'], trial=card['trial'], state=state, retry=False,
                  residue=residue, receipt_sha256=checksum, plan_sha256=card['plan_sha256'],
                  effect={'unknown': 'unknown', 'verified': 'completed'}.get(state, 'not_started'))
    if state == 'verified':
        require(not residue, 'unexpected_residue')
        expected = verify({**original(), 'retry.json': b'{"retry":[429,503]}\n'})
        require(canonical(data['report']) == canonical(expected), 'invalid_receipt')
        if at <= int(time.time()) < card['expires_at']:
            result['report'] = expected
        else:
            result['state'] = 'expired'
    else:
        require(data['report'] is None, 'invalid_receipt')
    return result


def run_once(fd, budget):
    """Никаких команд из запроса. До запуска вход и выход открывает владелец."""
    source = original()
    with tempfile.TemporaryDirectory(dir=f'/proc/self/fd/{fd}') as folder:
        root = Path(folder)
        for name in ('neighbor', 'key-marker', 'history'):
            (root / name).write_bytes(b'synthetic-only\n')
        job = root / 'copy'
        job.mkdir(mode=0o700)
        for name, content in source.items():
            (job / name).write_bytes(content)
        require(project(job) == source, 'copy_mismatch')
        (root / 'input').write_bytes(source['retry.json'])
        started = time.monotonic()
        with opened(root / 'input') as reader:
            out = os.open(job / 'retry.json', os.O_WRONLY | os.O_NOFOLLOW | os.O_TRUNC | os.O_CLOEXEC)
            try:
                proc = subprocess.run([sys.executable, '-I', '-B', '-S', str(HERE / 'sealed_fixture.py')],
                                      stdin=reader, stdout=out, stderr=subprocess.DEVNULL, env={}, cwd=job,
                                      close_fds=True, start_new_session=True, timeout=budget)
            finally:
                os.close(out)
        require(proc.returncode == 0, 'sealed_worker_failed')
        require(0 <= time.monotonic() - started < budget, 'worker_timeout')
        require(original() == source, 'bad_baseline')
        report = verify(project(job))
    # Предложение можно вернуть только после уборки копии и контрольных маркеров.
    require(not os.path.lexists(root), 'cleanup_unconfirmed')
    return report


def rehearse(path):
    terminal()
    with session(path, create=True) as fd:
        start = time.monotonic()
        card = identity('lab_' + secrets.token_hex(16), int(time.time()))
        data = dict(card=card, state='waiting', at=card['issued_at'], approved_at=None, report=None)
        persist(fd, data)
        decision = decide(dict(card, **plan()), rehearsal=True)
        at = int(time.time())
        require(card == identity(card['trial'], card['issued_at']), 'plan_changed')
        require(0 <= at - card['issued_at'] < DECISION_S
                and time.monotonic() - start < DECISION_S, 'decision_timeout')
        if not decision:
            persist(fd, dict(data, state='rejected', at=at))
            return snapshot(fd)
        # При потере сигнала после этого барьера восстановление только читает запись.
        data.update(state='unknown', at=at, approved_at=at)
        persist(fd, data)
        now = int(time.time())
        require(at <= now < card['expires_at'] - WORKER_S and
                time.monotonic() - start < VALID_S - WORKER_S, 'expired')
        report = run_once(fd, WORKER_S)
        finished = int(time.time())
        require(now <= finished < card['expires_at'] and time.monotonic() - start < VALID_S, 'expired')
        require(card == identity(card['trial'], card['issued_at']), 'plan_changed')
        persist(fd, dict(data, state='verified', report=report, at=finished))
        return snapshot(fd)


def recover(path):
    with session(path, create=False) as fd:
        return snapshot(fd)
