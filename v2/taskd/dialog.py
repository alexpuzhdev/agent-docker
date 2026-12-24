import hashlib
import json
import sys
import time
from functools import partial
from pathlib import Path
from typing import Any

from .contract import VM_ID
from .guest import ChannelLost, ChannelUnavailable, GuestProtocol, RelayStream
from .protocols import GuestChannel


class DialogCommand:
    """Разовый обмен с гостем. Содержимое чата не попадает в аргументы процесса."""

    def __init__(self, channel: GuestChannel) -> None:
        self.channel = channel

    def run(self, data: dict[str, Any]) -> dict[str, Any]:
        payload = data.pop('prompt', '').encode()
        message = {key: data[key] for key in ('action', 'conversation', 'turn', 'ticket', 'cwd') if key in data}
        operation = 'git-isolation' if data.get('action') in ('git-initial', 'git-check') else 'chat'
        message.update(op=operation, not_after=time.time() + 20)
        if payload:
            message.update(assignment_bytes=len(payload), assignment_sha256=hashlib.sha256(payload).hexdigest())
        try:
            reply, report = self.channel.request(message, payload or None)
        except ChannelUnavailable as problem:
            return {'state': 'refused', 'reason': str(problem)}
        except ChannelLost:
            return {'state': 'unknown', 'reason': 'Нет подтверждения от гостя. Проверьте состояние хода.'}
        if reply.get('ok') is True:
            return json.loads(report)
        return {'state': 'refused' if reply.get('definite', True) else 'unknown',
                'reason': str(reply.get('message') or 'Отказ гостевой службы')[:512]}


if __name__ == '__main__':
    if len(sys.argv) != 2 or not VM_ID.fullmatch(sys.argv[1]):
        raise SystemExit('Неверная ВМ')
    manage = Path(__file__).resolve().parents[1] / 'manage.sh'
    protocol = GuestProtocol(partial(RelayStream, manage, sys.argv[1]), reply_timeout=20)
    command = DialogCommand(protocol)
    print(json.dumps(command.run(json.loads(sys.stdin.buffer.read(128 * 1024))), ensure_ascii=False))
