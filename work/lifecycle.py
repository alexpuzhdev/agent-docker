"""Состояние поручения и устойчивое намерение остановки. Все вызовы внутри BEGIN IMMEDIATE."""

import time

from contract import LIFECYCLE, cancel_digest, fingerprint, require
from evidence import verify_intent, verify_report
from storage import enable_lifecycle, extended


def check_assignment(db, req):
    if extended(db):
        taken = db.execute('SELECT 1 FROM work_jobs WHERE subject=? AND assignment=?',
                           (req['subject'], req['assignment'])).fetchone()
        require(not taken, 'assignment_conflict')


def register(db, row, req, access):
    enable_lifecycle(db)
    check_assignment(db, req)
    db.execute('UPDATE tasks SET extension=? WHERE task=?', (LIFECYCLE, row['task']))
    db.execute("""INSERT INTO work_jobs(
        task, subject, instance, slot, auth, assignment, generation, fence, current_generation,
        current_fence, snapshot_ref, expires_at, state, version, changed_at)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'awaiting_operator', 1, ?)""",
               (row['task'], row['subject'], req['instance'], *access, req['assignment'],
                req['generation'], req['fence'], req['generation'], req['fence'],
                req['snapshot_ref'], req['expires_at'], row['accepted_at']))


def load(db, task):
    require(extended(db), 'task_not_found')
    row = db.execute("""SELECT t.*, j.*, c.token_hash, i.instance AS active_instance,
        i.epoch AS active_epoch, k.disposition AS intent, k.digest AS cancel_digest
        FROM tasks AS t JOIN work_jobs AS j ON t.task=j.task AND t.subject=j.subject
        JOIN customers AS c ON t.subject=c.subject JOIN identity AS i ON i.singleton=1
        LEFT JOIN work_cancels AS k ON j.task=k.task AND k.subject=t.subject
        WHERE t.task=? AND t.extension=?""", (task, LIFECYCLE)).fetchone()
    require(row is not None, 'task_not_found')
    require(row['instance'] == row['active_instance'], 'wrong_instance')
    require(row['epoch'] == row['active_epoch'], 'stale_epoch')
    require(row['token_hash'] == row['auth'], 'forbidden')
    verify_intent(row)
    return row


def bind(job, req):
    require(job['subject'] == req['subject'] and job['alias'] == req['target'], 'task_not_found')
    require(job['assignment'] == req['assignment'], 'binding_mismatch')
    require(job['generation'] == req['generation'], 'stale_generation')
    require(job['fence'] == req['fence'], 'stale_fence')
    if 'task' in req:
        require(job['task'] == req['task'] and job['digest'] == req['digest'], 'binding_mismatch')


def current(job):
    require(job['current_generation'] == job['generation'], 'stale_generation')
    require(job['current_fence'] == job['fence'], 'stale_fence')
    require(job['state'] != 'revoked', 'forbidden')


def in_time(job, now):
    require(job['changed_at'] <= now < job['expires_at'], 'expired')
    if job['run_before'] is not None and job['stopped_at'] is None:
        require(now < job['run_before'], 'expired')


def move(db, job, state, now, **updates):
    """Все имена столбцов задаёт код перехода. Один переход увеличивает версию ровно на 1."""
    updates.update(state=state, version=job['version'] + 1, changed_at=now)
    fields = ', '.join(name + '=?' for name in updates)
    changed = db.execute('UPDATE work_jobs SET ' + fields + ' WHERE task=? AND version=?',
                         (*updates.values(), job['task'], job['version']))
    require(changed.rowcount == 1, 'stale_version')
    return load(db, job['task'])


def canonical_receipt(job):
    """Квитанция приёма никогда не заменяется текущим снимком."""
    return dict(kind='submit', task=job['task'], target=job['alias'], digest=job['digest'],
                assignment=job['assignment'], generation=job['generation'], fence=job['fence'],
                expires_at=job['expires_at'], at=job['accepted_at'], version=1,
                synthetic=True, state='awaiting_operator', operator_required=True,
                effect='not_started', outcome=None, evidence='none', stopped=None, cancel='none')


def cancellation(db, subject, key_hash):
    if extended(db):
        return db.execute('SELECT * FROM work_cancels WHERE subject=? AND key_hash=?',
                          (subject, key_hash)).fetchone()


def cancel_receipt(job, record):
    return dict(kind='requestCancel', task=job['task'], target=job['alias'],
                assignment=job['assignment'], generation=job['generation'], fence=job['fence'],
                digest=record['digest'], submit_digest=job['digest'], version=record['version'],
                at=record['at'], intent='recorded', disposition=record['disposition'])


def request_cancel(db, job, req, key_hash, now):
    expected = cancel_digest(req)
    known = cancellation(db, job['subject'], key_hash)
    if known:
        require(known['task'] == job['task'] and known['digest'] == expected, 'key_conflict')
        return cancel_receipt(job, known)
    current(job)
    require(not job['intent'], 'cancel_exists')
    require(req['seen_version'] <= job['version'], 'stale_version')
    require(job['state'] not in ('rejected', 'cancelled'), 'already_terminal')
    # Между последним наблюдением и запросом мог прийти отчёт. Поздняя отмена
    # исключает успешную выдачу, но не отменяет установленный факт выполнения.
    late = job['stopped_at'] is not None
    disposition = 'late' if late else 'pending'
    db.execute('INSERT INTO work_cancels VALUES (?, ?, ?, ?, ?, ?, ?)',
               (job['subject'], key_hash, expected, job['task'], job['version'] + 1,
                disposition, now))
    state = 'cancel_late' if late else 'cancel_pending'
    if job['state'] in ('unknown', 'expired'):
        state = job['state']
    updated = move(db, job, state, now)
    return cancel_receipt(updated, cancellation(db, job['subject'], key_hash))


def stop_proof(job, at):
    return fingerprint(dict(kind='stopped', task=job['task'], digest=job['digest'],
                            delivery=job['delivery'], cancel=job['cancel_digest'], at=at))


def verify_termination(job):
    """Ни намерение, ни отдельная отметка времени не доказывают остановку."""
    state = job['state']
    if state == 'cancelled':
        require(job['intent'] == 'pending' and job['stopped_at'] == job['changed_at']
                and job['stop_proof'] == stop_proof(job, job['stopped_at'])
                and job['report'] is None and job['outcome'] is None, 'evidence_mismatch')
    elif job['report'] is not None or state in ('reported', 'cancel_late'):
        require(state in ('reported', 'cancel_late', 'revoked', 'expired', 'superseded')
                and job['stopped_at'] is not None, 'evidence_mismatch')
        report = verify_report(job, job['report'], job['outcome'], job['stopped_at'])
        require(report['effect'] == job['effect'], 'evidence_mismatch')
        if state == 'reported':
            require(not job['intent'] and job['stopped_at'] == job['changed_at'], 'evidence_mismatch')
            return report
    else:
        require(job['stopped_at'] is None and job['outcome'] is None, 'evidence_mismatch')


def snapshot(db, job, now):
    receipt = canonical_receipt(job)
    receipt['kind'] = 'status'
    state = job['state']
    if state != 'superseded':
        require(job['generation'] == job['current_generation'], 'stale_generation')
        require(job['fence'] == job['current_fence'], 'stale_fence')
    deadline = job['expires_at']
    if job['run_before'] is not None and job['stopped_at'] is None:
        deadline = min(deadline, job['run_before'])
    if state in ('awaiting_operator', 'accepted', 'dispatching', 'running', 'reported', 'cancel_pending'):
        if not job['changed_at'] <= now < deadline:
            job = move(db, job, 'expired', now)
            state = 'expired'
    report = verify_termination(job)
    evidence = 'quarantined' if job['report'] is not None else 'none'
    if state == 'reported':
        evidence = 'verified' if job['outcome'] == 'done' else 'reported'
    cancel = job['intent'] or 'none'
    if state == 'cancelled':
        cancel = 'confirmed'
    elif state == 'cancel_late':
        cancel = 'late'
    receipt.update(state=state, version=job['version'], at=job['changed_at'], effect=job['effect'],
                   operator_required=state == 'awaiting_operator',
                   outcome=job['outcome'] if state == 'reported' else None,
                   evidence=evidence, stopped=True if job['stopped_at'] is not None else None,
                   cancel=cancel, run_before=job['run_before'])
    return receipt, report


def query(db, req, task, key_hash, cancel_record, target):
    job = load(db, task)
    bind(job, req)
    method = req['method']
    if method in ('submit', 'lookup'):
        if cancel_record:
            return cancel_receipt(job, cancel_record)
        return canonical_receipt(job)
    now = int(time.time())
    if method == 'requestCancel':
        return request_cancel(db, job, req, key_hash, now)
    if job['state'] == 'reported':
        require(job['runtime_s'] <= target['max_runtime_s'], 'unsupported_mode')
    if method == 'status':
        status, _ = snapshot(db, job, now)
        return status
    require(method == 'result', 'unsupported_method')
    current(job)
    require(req['if_version'] == job['version'], 'stale_version')
    in_time(job, now)
    require(job['state'] == 'reported' and not job['intent'], 'result_unavailable')
    status, report = snapshot(db, job, now)
    require(report is not None, 'evidence_mismatch')
    return dict(snapshot=status, report=report,
                success=status['evidence'] == 'verified' and status['effect'] == 'completed')
