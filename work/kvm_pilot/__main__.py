"""Только подготовка A27. Даже полностью совпавший профиль не открывает запуск."""

import sys

if __name__ == '__main__' and not (sys.flags.isolated and sys.flags.no_site and sys.dont_write_bytecode):
    print('{"gate":"closed","pilot_ready":false,"synthetic":true,"error":"isolated_python_required"}')
    sys.exit(2)

import json
import os
import subprocess

import pilot_host
import pilot_lab
import pilot_loader
from pilot_machine import manifest
from pilot_review import decide
from pilot_spec import OUTSTANDING, Denied, canonical, plan, record, require, verify


def host(review):
    failed, facts = pilot_host.inspect()
    if failed or not facts:
        return 3, dict(host='blocked', failed_checks=failed or ['incomplete_preflight'])
    decision = 'not_requested'
    if review:
        card = dict(scope='preflight_only', **facts, **plan())
        fingerprint = canonical(card)
        if not decide(card, rehearsal=False):
            return 3, dict(host='blocked', review='rejected')
        failed, latest = pilot_host.inspect()
        require(not failed and latest == facts and
                fingerprint == canonical(dict(scope='preflight_only', **latest, **plan())), 'host_changed')
        decision = 'reviewed_only'
    return 4, dict(host='candidate', review=decision, outstanding=OUTSTANDING)


def dispatch(args):
    if args == ['plan']:
        return 0, dict(**plan(), outstanding=OUTSTANDING)
    if args == ['loader-plan']:
        return 0, dict(**manifest(), outstanding=OUTSTANDING)
    if args == ['loader-check']:
        failed, facts = pilot_host.inspect(loader=True)
        if failed or not facts:
            return 3, dict(host='blocked', failed_checks=failed or ['incomplete_preflight'])
        return 4, dict(host='candidate', staging='checked_only', dispatch='disabled',
                       loader_sha256=facts['loader_sha256'], outstanding=OUTSTANDING)
    if (len(args) == 2 and args[0] in ('loader-test', 'loader-status', 'loader-withdraw')
            and not args[1].startswith('-')):
        response = pilot_loader.local(*args)
        return (0 if response['state'] in ('verified', 'withdraw_requested') else 3), response
    if args in (['preflight'], ['review']):
        return host(args == ['review'])
    if args == ['compare']:
        raw = sys.stdin.buffer.read(1025)
        require(0 < len(raw) <= 1024, 'invalid_candidate')
        candidate = record(raw)
        require(all(isinstance(value, str) and value.isascii() for value in candidate.values()),
                'invalid_candidate')
        report = verify({key: value.encode('ascii') for key, value in candidate.items()})
        return 0, dict(scope='content_only', report=report)
    if len(args) == 2 and args[0] in ('rehearse', 'recover') and not args[1].startswith('-'):
        result = (pilot_lab.rehearse if args[0] == 'rehearse' else pilot_lab.recover)(args[1])
        return (0 if result['state'] == 'verified' else 3), result
    return 2, dict(error='usage', commands=['plan', 'preflight', 'review', 'compare',
                                            'rehearse NEW_DIR', 'recover DIR', 'loader-plan', 'loader-check',
                                            'loader-test STAGE', 'loader-status STAGE', 'loader-withdraw STAGE'])


def main(args):
    os.umask(0o077)
    try:
        code, result = dispatch(args)
    except Denied as error:
        code, result = 3, dict(error=str(error))
    except FileExistsError:
        code, result = 3, dict(error='state_exists')
    except subprocess.TimeoutExpired:
        code, result = 3, dict(error='worker_timeout')
    except KeyboardInterrupt:
        code, result = 3, dict(error='interrupted')
    except Exception:
        code, result = 3, dict(error='unavailable')
    print(json.dumps(dict(result, gate='closed', pilot_ready=False, synthetic=True),
                     sort_keys=True, separators=(',', ':')), flush=True)
    return code


if __name__ == '__main__':
    sys.exit(main(sys.argv[1:]))
