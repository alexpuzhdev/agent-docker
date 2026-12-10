"""Заглушка рабочего агента пилота.

Читает задачу из stdin и печатает детерминированный итог. Вместе с итогом
сообщает имена переменных окружения, которые видела: по ним тест проверяет,
что адрес и учётные данные корпоративной модели рабочему не переданы.
"""

import json
import os
import sys


class WorkerStubCommand:
    """Запуск заглушки рабочего."""

    @staticmethod
    def run():
        task = json.loads(sys.stdin.read())
        instructions = task['instructions']
        revision = 'доработ' in instructions.lower()
        summary = ('Доработка выполнена: замечание учтено.' if revision
                   else 'Задача выполнена: черновик готов.')
        print(json.dumps({'session': task['session'], 'summary': summary,
                          'instructions_seen': instructions[:200],
                          'environment_names': sorted(os.environ)}, ensure_ascii=False))


if __name__ == '__main__':
    WorkerStubCommand.run()
