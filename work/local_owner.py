"""Локальная сторона владельца Atrice. Не импортируется каналом заказчика."""

from datetime import datetime, timezone
import json
import os
import secrets
import sys
import time

from contract import MAX_INT, check_mode, fingerprint, require
from evidence import decision_binding, synthetic_check, terms, verify_approval, verify_report
from lifecycle import current, in_time, load, move, stop_proof
from storage import check_issued_access, locked, opaque


def authorized(root, db, job, now):
    current(job)
    check_issued_access(root, job)
    target = db.execute('SELECT * FROM targets WHERE subject=? AND alias=?',
                        (job['subject'], job['alias'])).fetchone()
    require(target is not None, 'forbidden')
    check_mode(terms(job), target)
    in_time(job, now)


def review_card(root, db, job, now):
    authorized(root, db, job, now)
    require(job['state'] == 'awaiting_operator' and job['version'] == 1 and not job['intent'],
            'stale_version')
    return dict(task=job['task'], version=job['version'], digest=job['digest'],
                accepted_at=job['accepted_at'], command=terms(job))


def review(root, task):
    """Не держим блокировку на время размышления. Сверяем всю карточку повторно."""
    require(sys.stdin.isatty() and sys.stdout.isatty() and os.ttyname(0) == os.ttyname(1), 'tty_required')
    with locked(root) as db:
        card = review_card(root, db, load(db, task), int(time.time()))
    challenge = secrets.token_hex(4)
    print('Atrice · Разовая синтетическая проверка без ВМ, сети и записи в проект.')
    print(json.dumps(card, sort_keys=True, indent=2))
    cmd = card['command']
    deadline = datetime.fromtimestamp(cmd['expires_at'], timezone.utc)
    print('Цель %s · проверка %s · лимит %s с · выдача до %s UTC' %
          (cmd['target'], cmd['input']['case'], cmd['limits']['runtime_s'],
           deadline.strftime('%Y-%m-%d %H:%M:%S')))
    print('Для разрешения введите APPROVE %s, для отказа REJECT %s.' % (challenge, challenge), flush=True)
    reply = sys.stdin.readline(64)
    decisions = {'APPROVE ' + challenge + '\n': 'approved', 'REJECT ' + challenge + '\n': 'rejected'}
    require(reply in decisions, 'no_decision')
    decision = decisions[reply]
    with locked(root) as db:
        job = load(db, task)
        now = int(time.time())
        require(fingerprint(card) == fingerprint(review_card(root, db, job, now)), 'stale_version')
        state = 'accepted' if decision == 'approved' else 'rejected'
        return move(db, job, state, now, decision=decision, decided_at=now,
                    decision_binding=decision_binding(job, decision, now))


def finish(db, job, outcome, now):
    require(job['state'] in ('running', 'cancel_pending') and job['delivered_at'] is not None,
            'invalid_transition')
    text = synthetic_check(job, outcome, now)
    report = verify_report(job, text, outcome, now)
    # Отчёт мог обогнать фактическую остановку. Сохраняем эффект для сверки.
    late = bool(job['intent'])
    return move(db, job, 'cancel_late' if late else 'reported', now, stopped_at=now,
                outcome=outcome, effect=report['effect'], report=text)


def fixture(root, task, version, action):
    """Один явный шаг подставного исполнителя. Никаких внешних команд и входных отчётов."""
    with locked(root) as db:
        job = load(db, task)
        now = int(time.time())
        require(job['version'] == version, 'stale_version')
        current(job)
        state = job['state']
        require(state not in ('rejected', 'cancelled', 'cancel_late'), 'already_terminal')
        if action == 'advance':
            require(max(job['generation'], job['fence']) < MAX_INT, 'capacity')
            return move(db, job, 'superseded', now,
                        current_generation=job['generation'] + 1, current_fence=job['fence'] + 1)
        if action == 'revoke':
            return move(db, job, 'revoked', now)
        if action == 'stop':
            # Разрешено подтвердить прекращение и после истечения срока. Нового запуска нет.
            require(job['intent'] == 'pending' and job['stopped_at'] is None
                    and state in ('cancel_pending', 'unknown', 'expired'), 'invalid_transition')
            return move(db, job, 'cancelled', now, stopped_at=now, stop_proof=stop_proof(job, now))
        if action == 'lost':
            require(job['delivery'] and state in ('dispatching', 'running', 'cancel_pending'),
                    'invalid_transition')
            return move(db, job, 'unknown', now, effect='unknown')

        authorized(root, db, job, now)
        verify_approval(job)
        if action == 'start':
            require(state == 'accepted' and not job['delivery'] and not job['intent'], 'invalid_transition')
            return move(db, job, 'dispatching', now, delivery=opaque('dlv'), sent_at=now, effect='unknown')
        if action == 'deliver':
            require(state == 'dispatching' and job['delivery'] and not job['intent'], 'invalid_transition')
            return move(db, job, 'running', now, delivered_at=now,
                        run_before=min(job['expires_at'], now + job['runtime_s']))
        require(action in ('done', 'blocked', 'failed'), 'invalid_transition')
        return finish(db, job, action, now)
