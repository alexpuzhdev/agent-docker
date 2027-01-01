"""Локальный стенд. init доступен только при создании отдельного процесса владельцем."""

import json
import os
from pathlib import Path
import sys

from contract import FRAME, VERSION, Refusal, parse
from customer import handle
from storage import initialize


def serve(root, fd):
    while line := sys.stdin.buffer.readline(FRAME + 1):
        try:
            response = handle(root, fd, parse(line))
        except Refusal as exc:
            response = {'ok': False, 'contract': VERSION, 'error': str(exc)}
        except Exception:
            # Ни текст исключения, ни адрес хранилища не принадлежат клиенту.
            response = {'ok': False, 'contract': VERSION, 'error': 'unavailable'}
        print(json.dumps(response, separators=(',', ':')), flush=True)
        if len(line) > FRAME or not line.endswith(b'\n'):
            return 2
    return 0


def main(args):
    os.umask(0o077)
    if len(args) == 2 and args[0] == 'init':
        initialize(Path(args[1]).absolute())
        return 0
    if len(args) == 3 and args[0] == 'serve' and args[2].isascii() and args[2].isdigit():
        fd = int(args[2])
        if 3 <= fd <= 2**31 - 1:
            return serve(Path(args[1]).absolute(), fd)
    print('usage: python3 -I -B work init DIR | serve DIR FD', file=sys.stderr)
    return 2


if __name__ == '__main__':
    try:
        sys.exit(main(sys.argv[1:]))
    except BrokenPipeError:
        os._exit(1)  # Ответ мог потеряться после фиксации. Никаких повторов или отмены.
    except Exception:
        sys.exit('work stand unavailable')
