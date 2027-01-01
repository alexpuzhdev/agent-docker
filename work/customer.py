"""Приём синтетических поручений. Здесь нет диспетчера или исполнителя."""

import hashlib
import time

import lifecycle
from contract import (CAPABILITY, CASES, EXTENDED, FIELDS, LIFECYCLE, TTL, VERSION,
                      cancel_digest, check_mode, digest, require)
from evidence import MAX_REPORT
from storage import opaque, transaction

MAX_PENDING = 32
MAX_TASKS = 4096


def describe(db, subject):
    rows = db.execute('SELECT alias, revision, policy_rev, max_runtime_s FROM targets '
                      'WHERE subject=? ORDER BY alias', (subject,))
    return {
        'methods': list(FIELDS), 'capability': CAPABILITY, 'profile': 'synthetic',
        'network': 'deny', 'effects': [], 'model_calls': 0, 'delegations': 0,
        'cases': CASES, 'targets': [dict(row) for row in rows], 'ttl_s': TTL,
        'max_pending': MAX_PENDING, 'max_tasks': MAX_TASKS,
    }


def prepare(db, req, now):
    subject = req['subject']
    db.execute('DELETE FROM projections WHERE subject=? AND expires_at<=?', (subject, now))
    count = db.execute('SELECT count(*) FROM projections WHERE subject=?', (subject,)).fetchone()[0]
    require(count < MAX_PENDING, 'capacity')
    view = {'snapshot_ref': opaque('view'), 'expires_at': now + TTL}
    view['digest'] = digest(dict(req, method='submit', **view))
    db.execute('INSERT INTO projections VALUES (?, ?, ?, ?)',
               (view['snapshot_ref'], subject, view['digest'], view['expires_at']))
    return view


def accept(db, req, key_hash, now):
    """В одной транзакции расходуем проекцию и фиксируем единственную задачу."""
    require(now < req['expires_at'] <= now + TTL, 'expired')
    require(digest(req) == req['digest'], 'digest_mismatch')
    used = db.execute('DELETE FROM projections WHERE ref=? AND subject=? AND digest=? AND expires_at=?',
                      (req['snapshot_ref'], req['subject'], req['digest'], req['expires_at']))
    require(used.rowcount == 1, 'invalid_projection')
    count = db.execute('SELECT count(*) FROM tasks WHERE subject=?', (req['subject'],)).fetchone()[0]
    require(count < MAX_TASKS, 'capacity')
    task = opaque('task')
    db.execute('INSERT INTO tasks(subject, key_hash, digest, task, epoch, alias, revision, '
               'policy_rev, fixture, runtime_s, accepted_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)',
               (req['subject'], key_hash, req['digest'], task, req['epoch'], req['target'],
                req['input']['revision'], req['policy_rev'], req['input']['case'],
                req['limits']['runtime_s'], now))
    return db.execute('SELECT * FROM tasks WHERE task=?', (task,)).fetchone()


def receipt(db, req, target, access):
    method = req['method']
    live = 'extension' in req
    key_hash = cancel_record = by_key = None
    if 'key' in req:
        key_hash = hashlib.sha256(req['key'].encode('ascii')).digest()
        by_key = db.execute('SELECT * FROM tasks WHERE subject=? AND key_hash=?',
                            (req['subject'], key_hash)).fetchone()
        cancel_record = lifecycle.cancellation(db, req['subject'], key_hash)
    if method in ('status', 'requestCancel', 'result'):
        require(by_key is None, 'key_conflict')
        if cancel_record:
            require(cancel_record['digest'] == cancel_digest(req), 'key_conflict')
        row = db.execute('SELECT * FROM tasks WHERE subject=? AND alias=? AND task=?',
                         (req['subject'], req['target'], req['task'])).fetchone()
        require(row is not None, 'task_not_found')
    elif req.get('for_method') == 'requestCancel':
        require(by_key is None, 'key_conflict')
        require(cancel_record is not None, 'not_found')
        require(cancel_record['digest'] == req['digest'], 'key_conflict')
        row = db.execute('SELECT * FROM tasks WHERE subject=? AND task=?',
                         (req['subject'], cancel_record['task'])).fetchone()
        require(row is not None, 'unavailable')
        require(row['alias'] == req['target'], 'key_conflict')
    else:
        require(cancel_record is None, 'key_conflict')
        row = by_key
        if row is not None:
            require(row['epoch'] == req['epoch'], 'stale_epoch')
            require(row['alias'] == req['target'] and row['digest'] == req['digest'], 'key_conflict')
            if method == 'submit':
                require(row['digest'] == digest(req), 'key_conflict')
        else:
            require(method == 'submit', 'not_found')
            check_mode(req, target)
            row = accept(db, req, key_hash, int(time.time()))
            if live:
                lifecycle.register(db, row, req, access)
                row = db.execute('SELECT * FROM tasks WHERE task=?', (row['task'],)).fetchone()

    # Повтор читает ту же квитанцию и не продлевает право запуска.
    require(row['epoch'] == req['epoch'], 'stale_epoch')
    require(row['revision'] == target['revision'], 'stale_revision')
    require(row['policy_rev'] == target['policy_rev'], 'stale_policy')
    extension = row['extension'] if 'extension' in row.keys() else None
    require(extension == req.get('extension'), 'extension_mismatch')
    if live:
        return lifecycle.query(db, req, row['task'], key_hash, cancel_record, target)
    return {'task': row['task'], 'target': row['alias'], 'digest': row['digest'],
            'version': 1, 'at': row['accepted_at'], 'state': 'accepted', 'synthetic': True,
            'operator_required': False, 'effect': 'not_started', 'outcome': None}


def handle(root, fd, req):
    with transaction(root, fd) as (db, subject, access):
        identity = db.execute('SELECT instance, epoch FROM identity WHERE singleton=1').fetchone()
        require(identity is not None, 'unavailable')
        pins = dict(identity, subject=subject, contract=VERSION)
        if 'extension' in req:
            pins['extension'] = LIFECYCLE
        if req['method'] == 'describe':
            result = describe(db, subject)
            if 'extension' in req:
                result.update(methods=list(EXTENDED), approval='local_human',
                              max_report_bytes=MAX_REPORT, cancel='durable_intent')
        else:
            require(req['subject'] == subject, 'forbidden')
            require(req['instance'] == pins['instance'], 'wrong_instance')
            require(req['epoch'] == pins['epoch'], 'stale_epoch')
            target = db.execute('SELECT * FROM targets WHERE subject=? AND alias=?',
                                (subject, req['target'])).fetchone()
            require(target is not None, 'forbidden')
            if req['method'] == 'prepare':
                check_mode(req, target)
                if 'extension' in req:
                    lifecycle.check_assignment(db, req)
                result = prepare(db, req, int(time.time()))
            else:
                result = receipt(db, req, target, access)
    # Только после COMMIT.
    return dict(pins, ok=True, result=result)
