"""atrice.work/1.0. Закрытая схема и отпечаток команды, без доступа к стенду."""

import hashlib
import json
import re

VERSION = 'atrice.work/1.0'
LIFECYCLE = 'lifecycle/1'
CAPABILITY = 'synthetic.check'
CASES = ('baseline', 'replay')
TTL = 60
FRAME = 8192
MAX_INT = (1 << 53) - 1

BASE = {'method', 'contract'}
PINNED = BASE | {'subject', 'instance', 'epoch', 'target'}
PREPARE = PINNED | {'capability', 'profile', 'network', 'effects', 'policy_rev', 'input', 'limits'}
INTENT = PREPARE | {'snapshot_ref', 'expires_at'}
FIELDS = {
    'describe': BASE,
    'prepare': PREPARE,
    'submit': INTENT | {'key', 'digest'},
    'lookup': PINNED | {'key', 'digest'},
    'status': PINNED | {'task'},
}
ASSIGNMENT = {'assignment', 'generation', 'fence', 'extension'}
BOUND = PINNED | ASSIGNMENT | {'task', 'digest'}
EXTENDED = {
    'describe': BASE | {'extension'},
    'prepare': PREPARE | ASSIGNMENT,
    'submit': FIELDS['submit'] | ASSIGNMENT,
    'lookup': FIELDS['lookup'] | ASSIGNMENT | {'for_method'},
    'status': BOUND,
    'requestCancel': BOUND | {'key', 'seen_version'},
    'result': BOUND | {'if_version'},
}


class Refusal(Exception):
    """Наружу передаётся только фиксированный код."""


def require(condition, code='invalid_request'):
    if not condition:
        raise Refusal(code)


def unique(pairs):
    obj = {}
    for name, value in pairs:
        require(name not in obj)
        obj[name] = value
    return obj


def reject_number(_):
    raise Refusal('invalid_request')


def matches(value, pattern):
    return isinstance(value, str) and re.fullmatch(pattern, value, re.ASCII) is not None


def integer(value, minimum=0, maximum=MAX_INT):
    return type(value) is int and minimum <= value <= maximum


def parse(line):
    require(len(line) <= FRAME and line.endswith(b'\n'))
    try:
        req = json.loads(line.decode('utf-8'), object_pairs_hook=unique,
                         parse_float=reject_number, parse_constant=reject_number)
    except (ValueError, RecursionError):
        raise Refusal('invalid_request') from None
    require(type(req) is dict)
    require(req.get('contract') == VERSION, 'unsupported_version')
    method = req.get('method')
    schema = FIELDS
    if 'extension' in req:
        require(req['extension'] == LIFECYCLE, 'unsupported_extension')
        schema = EXTENDED
    require(isinstance(method, str) and method in schema, 'unsupported_method')
    if 'trace' in req:
        require(matches(req.pop('trace'), r'[a-zA-Z0-9._-]{1,64}'))
    if 'attempt' in req:
        require(integer(req.pop('attempt'), 1, 65535))
    require(req.keys() == schema[method])
    if method == 'describe':
        return req
    require(matches(req['subject'], r'cus_[0-9a-f]{32}'))
    require(matches(req['instance'], r'ins_[0-9a-f]{32}'))
    require(integer(req['epoch'], 1))
    require(matches(req['target'], r'[a-z][a-z0-9-]{0,31}'))
    if schema is EXTENDED:
        require(matches(req['assignment'], r'job_[a-zA-Z0-9._-]{1,64}'))
        require(integer(req['generation'], 1) and integer(req['fence'], 1))
        if method == 'lookup':
            require(req['for_method'] in ('submit', 'requestCancel'))
        if method == 'requestCancel':
            require(integer(req['seen_version'], 1))
        if method == 'result':
            require(integer(req['if_version'], 1))
    if 'key' in req:
        require(matches(req['key'], r'[a-zA-Z0-9._-]{1,128}'))
    if 'digest' in req:
        require(matches(req['digest'], r'sha256-v1:[0-9a-f]{64}'))
    if 'task' in req:
        require(matches(req['task'], r'task_[0-9a-f]{32}'))
    if method == 'submit':
        require(matches(req['snapshot_ref'], r'view_[0-9a-f]{32}'))
        require(integer(req['expires_at'], 1))
    if method in ('prepare', 'submit'):
        data, limits = req['input'], req['limits']
        require(type(data) is dict and data.keys() == {'revision', 'case'})
        require(type(limits) is dict and limits.keys() == {'runtime_s', 'model_calls', 'delegations'})
        require(all(integer(v) for v in limits.values()))
        for name in ('capability', 'profile', 'network', 'policy_rev'):
            require(matches(req[name], r'[a-z0-9._-]{1,48}'))
        require(all(matches(v, r'[a-z0-9._-]{1,48}') for v in data.values()))
        require(type(req['effects']) is list and all(matches(e, r'[a-z._-]{1,32}') for e in req['effects']))
    return req


def fingerprint(body):
    raw = json.dumps(body, sort_keys=True, separators=(',', ':'), allow_nan=False).encode('ascii')
    return 'sha256-v1:' + hashlib.sha256(raw).hexdigest()


def digest(command):
    """Только проверенные поля submit. Ключ адресует квитанцию отдельно."""
    fields = INTENT | ASSIGNMENT if 'extension' in command else INTENT
    return fingerprint({name: command[name] for name in fields})


def cancel_digest(command):
    # digest исходного submit обязательно участвует в отпечатке отмены.
    return fingerprint({name: command[name] for name in EXTENDED['requestCancel'] - {'key'}})


def check_mode(req, target):
    require(req['input']['revision'] == target['revision'], 'stale_revision')
    require(req['policy_rev'] == target['policy_rev'], 'stale_policy')
    limits = req['limits']
    require(req['capability'] == CAPABILITY and req['profile'] == 'synthetic'
            and req['network'] == 'deny' and req['effects'] == []
            and req['input']['case'] in CASES
            and 1 <= limits['runtime_s'] <= target['max_runtime_s']
            and limits['model_calls'] == limits['delegations'] == 0, 'unsupported_mode')
