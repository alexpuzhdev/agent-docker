"""Оператор: подтверждения, отказы, отмена и разбор сбоев (CLI хоста).

Отдельный процесс над той же базой: модельный цикл и исполнитель его не
ждут и не знают о нём. Каждое решение — переход «если задача всё ещё в
нужном состоянии» и запись аудита в одной транзакции.

    python3 -m taskd.operator_cli pending
    python3 -m taskd.operator_cli show tsk_…
    python3 -m taskd.operator_cli approve tsk_…
    python3 -m taskd.operator_cli reject tsk_… [причина]
    python3 -m taskd.operator_cli cancel tsk_…
    python3 -m taskd.operator_cli resolve tsk_… fail [причина]
    python3 -m taskd.operator_cli sessions
    python3 -m taskd.operator_cli release-session vm-07:atr-…
    python3 -m taskd.operator_cli audit [--verify]
"""

import argparse
import getpass
import json
import sys

from . import contract, paths
from .policy import Principals
from .service import Refusal, TaskService
from .store import TaskStore


class OperatorCommand:
    """Команды оператора: pending, show, approve, reject, cancel, resolve, sessions, audit."""

    @staticmethod
    def printable(value):
        """JSON для терминала: тексты рабочих и модели — без управляющих символов."""
        return contract.TextPolicy.safe_text(json.dumps(value, ensure_ascii=False, indent=2), 1 << 20)

    @staticmethod
    def run(argv=None):
        parser = argparse.ArgumentParser(description='Решения оператора сервиса задач Atrice')
        parser.add_argument('command', choices=('pending', 'show', 'approve', 'reject', 'cancel', 'resolve',
                                                'sessions', 'release-session', 'audit'))
        parser.add_argument('task_id', nargs='?')
        parser.add_argument('rest', nargs='*')
        parser.add_argument('--verify', action='store_true')
        parser.add_argument('--operator', default='operator:' + getpass.getuser())
        arguments = parser.parse_args(argv)
        store = TaskStore(paths.StatePaths.store_path())
        service = TaskService(store, Principals.load(paths.StatePaths.principals_path()))
        needs_task = arguments.command in ('show', 'approve', 'reject', 'cancel', 'resolve')
        if needs_task and not contract.TASK_ID.match(arguments.task_id or ''):
            print('Нужен task_id вида tsk_…', file=sys.stderr)
            return 2
        try:
            if arguments.command == 'pending':
                result = service.pending()
            elif arguments.command == 'show':
                result = service.show(arguments.task_id)
            elif arguments.command == 'approve':
                result = service.approve(arguments.operator, arguments.task_id)
            elif arguments.command == 'reject':
                result = service.reject(arguments.operator, arguments.task_id, ' '.join(arguments.rest) or None)
            elif arguments.command == 'cancel':
                result = service.cancel(arguments.operator, arguments.task_id)
            elif arguments.command == 'resolve':
                decision = arguments.rest[0] if arguments.rest else ''
                result = service.resolve(arguments.operator, arguments.task_id, decision,
                                         ' '.join(arguments.rest[1:]) or None)
            elif arguments.command == 'release-session':
                if not contract.SESSION_ID.fullmatch(arguments.task_id or ''):
                    print('Нужен session_id вида vm-07:atr-…', file=sys.stderr)
                    return 2
                result = service.release_session(arguments.operator, arguments.task_id)
            elif arguments.command == 'sessions':
                result = store.session_overview()
            else:
                result = {'verified': store.verify_audit()} if arguments.verify else store.audit_records()
        except Refusal as refusal:
            print(OperatorCommand.printable(refusal.result()))
            return 1
        print(OperatorCommand.printable(result))
        return 0


if __name__ == '__main__':
    sys.exit(OperatorCommand.run())
