"""Привязка решения и ограниченного отчёта к синтетической задаче."""

import json

from contract import CAPABILITY, LIFECYCLE, VERSION, digest, fingerprint, matches, require

MAX_REPORT = 2048
EXPECTED = {'baseline': 10, 'replay': 3}


def terms(job):
    """Восстановление точного намерения без клиентского ключа и транспортных полей."""
    return dict(contract=VERSION, extension=LIFECYCLE, method='submit', subject=job['subject'],
                instance=job['instance'], epoch=job['epoch'], target=job['alias'],
                assignment=job['assignment'], generation=job['generation'], fence=job['fence'],
                capability=CAPABILITY, profile='synthetic', network='deny', effects=[],
                input={'case': job['fixture'], 'revision': job['revision']},
                limits={'runtime_s': job['runtime_s'], 'model_calls': 0, 'delegations': 0},
                policy_rev=job['policy_rev'], snapshot_ref=job['snapshot_ref'],
                expires_at=job['expires_at'])


def verify_intent(job):
    require(job['fixture'] in EXPECTED and digest(terms(job)) == job['digest'], 'binding_mismatch')


def decision_binding(job, decision, at):
    return fingerprint(dict(task=job['task'], digest=job['digest'], version=1,
                            decision=decision, at=at, accepted_at=job['accepted_at']))


def verify_approval(job):
    verify_intent(job)
    require(job['decision'] == 'approved' and job['decided_at'] is not None
            and job['accepted_at'] <= job['decided_at'] < job['expires_at']
            and job['decision_binding'] == decision_binding(job, 'approved', job['decided_at']),
            'approval_required')


def synthetic_check(job, outcome, at):
    """Фиксированный набор данных. Ни одного байта от проекта или гостя."""
    observed = None
    if outcome == 'done':
        if job['fixture'] == 'baseline':
            observed = sum((2, 3, 5))
        else:
            observed = len(set(('a', 'b', 'a', 'c', 'b')))
    return encode_report(job, outcome, at, observed)


def encode_report(job, outcome, at, observed):
    data = dict(task=job['task'], digest=job['digest'], subject=job['subject'],
                instance=job['instance'], epoch=job['epoch'], target=job['alias'],
                assignment=job['assignment'], generation=job['generation'], fence=job['fence'],
                snapshot_ref=job['snapshot_ref'], revision=job['revision'], policy_rev=job['policy_rev'],
                expires_at=job['expires_at'], approved_at=job['decided_at'],
                delivery=job['delivery'], sent_at=job['sent_at'], delivered_at=job['delivered_at'],
                run_before=job['run_before'], at=at, outcome=outcome, check=job['fixture'],
                observed=observed, effect='completed' if outcome == 'done' else 'unknown')
    data['proof_digest'] = fingerprint(data)
    return json.dumps(data, sort_keys=True, separators=(',', ':'))


def verify_report(job, text, outcome, at):
    """Проверяем весь канонический отчёт по локальным фактам, включая размер, типы и время."""
    verify_approval(job)
    require(isinstance(text, str) and len(text) <= MAX_REPORT and text.isascii()
            and outcome in ('done', 'blocked', 'failed')
            and matches(job['delivery'], r'dlv_[0-9a-f]{32}')
            and job['delivered_at'] is not None and job['sent_at'] is not None
            and job['run_before'] == min(job['expires_at'], job['delivered_at'] + job['runtime_s'])
            and job['decided_at'] <= job['sent_at'] <= job['delivered_at'] <= at < job['run_before'],
            'evidence_mismatch')
    expected = EXPECTED[job['fixture']] if outcome == 'done' else None
    require(text == encode_report(job, outcome, at, expected), 'evidence_mismatch')
    return json.loads(text)
