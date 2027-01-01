"""Отдельная точка входа службы A27. Нет маршрута к физическому исполнению."""

import sys

if __name__ == '__main__' and not (sys.flags.isolated and sys.flags.no_site and sys.dont_write_bytecode):
    print('{"error":"isolated_python_required","gate":"closed","pilot_ready":false,"dispatch":"disabled"}')
    sys.exit(2)

import os
from pathlib import Path

BASE = Path(__file__).resolve().parent.parent
sys.path[:0] = [str(BASE), str(BASE.parent)]

import a27_mock
import a27_policy
import a27_supervisor
import a27_ubuntu
from a27_ledger import storage
from pilot_bridge import ordered
from pilot_spec import Denied, canonical


def dispatch(args):
    if args == ['plan']:
        return 0, dict(**a27_policy.specification(), outstanding=a27_ubuntu.UNAVAILABLE)
    if args == ['check']:
        return 3, dict(state='blocked', outstanding=a27_ubuntu.UNAVAILABLE)
    if args == ['ubuntu-check']:
        return 4, a27_ubuntu.inspect()
    if (len(args) != 2 or args[0] not in ('enroll', 'simulate', 'withdraw', 'status', 'reconcile')
            or not args[1] or args[1].startswith('-')):
        return 2, dict(error='usage')
    op, root = args
    with storage(root, create=op == 'enroll') as book:
        if op == 'withdraw':
            with ordered(book.fd, withdrawing=True):
                return 0, book.withdraw()
        if op == 'simulate':
            a27_supervisor.run(book, a27_mock.FixtureOS(), a27_mock.pins())
        if op == 'reconcile':
            result = a27_supervisor.reconcile(book, a27_mock.pins())
        else:
            result = a27_supervisor.status(book, a27_mock.pins())
        return (0 if result['state'] in ('offered', 'verified') else 3), result


def main(args):
    os.umask(0o077)
    try:
        code, payload = dispatch(args)
    except Denied as exc:
        code, payload = 3, dict(error=str(exc))
    except FileExistsError:
        code, payload = 3, dict(error='already_reserved')
    except KeyboardInterrupt:
        code, payload = 3, dict(error='interrupted')
    except Exception:
        code, payload = 3, dict(error='unavailable')
    evidence = 'simulated' if args[:1] in (['simulate'], ['status'], ['reconcile']) else 'none'
    if code == 4 and args == ['ubuntu-check']:
        evidence = 'static_only'
    print(canonical(dict(payload, scope=a27_policy.SCOPE, gate='closed', dispatch='disabled',
                         synthetic=True, pilot_ready=False, os_evidence=evidence)).decode(),
          flush=True)
    return code


if __name__ == '__main__':
    sys.exit(main(sys.argv[1:]))
