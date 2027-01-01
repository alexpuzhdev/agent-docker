"""Интерактивная проверка lifecycle/1. Всегда отдельный временный стенд, решение только в review."""

import json
from pathlib import Path
import secrets
import subprocess
import sys
from tempfile import TemporaryDirectory

sys.path.insert(0, str(Path(__file__).resolve().parent))
from demo import STAND, VERSION, call

EXTENSION = 'lifecycle/1'


def run(root, cancel):
    subprocess.run([*STAND, 'init', root], check=True, timeout=10)

    def request(body):
        reply = call(root, body)
        if reply['extension'] != EXTENSION:
            raise RuntimeError
        return reply

    info = request(dict(contract=VERSION, method='describe', extension=EXTENSION))
    if not {'requestCancel', 'result'} <= set(info['result']['methods']):
        raise RuntimeError
    target = next(t for t in info['result']['targets'] if t['alias'] == 'sample')
    pins = {k: info[k] for k in ('contract', 'extension', 'subject', 'instance', 'epoch')}
    pins.update(target=target['alias'], assignment='job_' + secrets.token_hex(12), generation=1, fence=1)
    terms = dict(pins, method='prepare', capability='synthetic.check', profile='synthetic', network='deny',
                 effects=[], policy_rev=target['policy_rev'], input={'case': 'replay', 'revision': target['revision']},
                 limits={'runtime_s': 5, 'delegations': 0, 'model_calls': 0})
    view = request(terms)['result']
    submit = dict(terms, method='submit', key=secrets.token_hex(16), **view)
    receipt = request(submit)['result']
    if receipt['digest'] != view['digest'] or receipt['state'] != 'awaiting_operator':
        raise RuntimeError
    task = receipt['task']
    bound = dict(pins, digest=receipt['digest'], task=task)

    def status():
        snap = request(dict(bound, method='status'))['result']
        if any(snap[k] != bound[k] for k in ('task', 'target', 'digest', 'assignment', 'generation', 'fence')):
            raise RuntimeError
        return snap

    # Только владелец временного стенда запускает review и подставные события.
    subprocess.run([*STAND, 'review', root, task], check=True)
    snap = status()
    if snap['state'] == 'rejected':
        print(json.dumps(snap))
        return
    if snap['state'] != 'accepted':
        raise RuntimeError

    def step(action, before):
        subprocess.run([*STAND, 'fixture', root, task, str(before['version']), action],
                       check=True, timeout=10, stdout=subprocess.DEVNULL)
        return status()

    snap = step('deliver', step('start', snap))
    if cancel:
        intent = dict(bound, method='requestCancel', key=secrets.token_hex(16), seen_version=snap['version'])
        record = request(intent)['result']
        if record['intent'] != 'recorded':
            raise RuntimeError
        pending = status()
        if pending['state'] != 'cancel_pending' or pending['stopped'] is not None:
            raise RuntimeError
        print(json.dumps(pending), flush=True)
        final = step('stop', pending)
        if final['state'] != 'cancelled' or final['stopped'] is not True:
            raise RuntimeError
        print(json.dumps(final))
    else:
        snap = step('done', snap)
        result = request(dict(bound, method='result', if_version=snap['version']))['result']
        if result['snapshot'] != snap or result['report']['digest'] != view['digest'] or not result['success']:
            raise RuntimeError
        print(json.dumps(result))


if __name__ == '__main__':
    if sys.argv[1:] not in ([], ['--cancel']):
        sys.exit('usage: python3 -I -B work/lifecycle_demo.py [--cancel]')
    try:
        with TemporaryDirectory() as folder:
            run(Path(folder) / 'stand', '--cancel' in sys.argv)
    except Exception:
        sys.exit('Демо завершено без подтверждённого результата. Для решения нужен локальный терминал.')
