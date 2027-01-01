"""Проверка со стороны заказчика. Протокол идёт только через каналы процесса."""

import json
from pathlib import Path
import secrets
import subprocess
import sys
from tempfile import TemporaryDirectory

STAND = [sys.executable, '-I', '-B', str(Path(__file__).resolve().parent)]
VERSION = 'atrice.work/1.0'


def call(root, request, lose_reply=False):
    data = json.dumps(request).encode('ascii') + b'\n'
    with (root / 'customer-a.cap').open('rb') as cap:
        fd = cap.fileno()
        command = [*STAND, 'serve', root, str(fd)]
        if lose_reply:
            with subprocess.Popen(command, pass_fds=(fd,), stdin=subprocess.PIPE, stdout=subprocess.PIPE) as proc:
                proc.stdout.close()  # Получатель исчез ещё до записи ответа.
                proc.stdin.write(data)
                proc.stdin.close()
                if proc.wait(timeout=10) != 1:
                    raise RuntimeError
            return
        reply = subprocess.run(command, pass_fds=(fd,), input=data, stdout=subprocess.PIPE,
                               check=True, timeout=10)
    response = json.loads(reply.stdout)
    if not response['ok'] or response['contract'] != VERSION:
        raise RuntimeError
    for name in ('subject', 'instance', 'epoch'):
        if name in request and request[name] != response[name]:
            raise RuntimeError
    return response


def demo(root):
    subprocess.run([*STAND, 'init', root], check=True, timeout=10)
    info = call(root, {'contract': VERSION, 'method': 'describe'})
    target = 'sample'
    selected = next(t for t in info['result']['targets'] if t['alias'] == target)
    pins = {k: info[k] for k in ('contract', 'subject', 'instance', 'epoch')}
    pins['target'] = target
    terms = dict(pins, capability='synthetic.check', profile='synthetic', network='deny', effects=[],
                 policy_rev=selected['policy_rev'], input={'case': 'replay', 'revision': selected['revision']},
                 limits={'runtime_s': 1, 'model_calls': 0, 'delegations': 0})
    prepared = call(root, dict(terms, method='prepare'))['result']
    # Сохраняем ключ и точную команду до первой отправки, сохраняем их при рестарте приёмника.
    command = dict(terms, method='submit', key=secrets.token_hex(16), **prepared)
    call(root, dict(command, attempt=1), lose_reply=True)
    lookup = dict(pins, method='lookup', key=command['key'], digest=command['digest'])
    receipt = call(root, lookup)['result']
    replay = call(root, dict(command, attempt=2))['result']
    status = call(root, dict(pins, method='status', task=receipt['task']))['result']
    if not (receipt == replay == status and receipt['digest'] == command['digest']
            and receipt['state'] == 'accepted' and receipt['effect'] == 'not_started'):
        raise RuntimeError
    print(json.dumps({'contract': VERSION, 'task': receipt['task'], 'state': receipt['state'],
                      'effect': receipt['effect'], 'synthetic': True,
                      'reply_lost': True, 'confirmed_by': ['lookup', 'submit', 'status']}))


if __name__ == '__main__':
    try:
        with TemporaryDirectory() as folder:
            demo(Path(folder) / 'stand')
    except Exception:
        sys.exit('Не удалось подтвердить единственную квитанцию стенда.')
