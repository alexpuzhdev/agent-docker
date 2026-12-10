"""Где лежит состояние сервиса задач на хосте.

.v2-state/orchestrator/ (или $V2_STATE_DIR/orchestrator/) — тот же каталог,
что у профиля оркестратора (/orchestrator в TUI): 0700, в ВМ не монтируется.
  tasks.db         — задачи, сессии, ключи повтора, аудит;
  principals.json  — права принципалов (пишет оператор).
"""

import os
from pathlib import Path

V2 = Path(__file__).resolve().parent.parent


class StatePaths:
    """Пути состояния сервиса задач на хосте."""

    @staticmethod
    def state_dir():
        root = os.environ.get('V2_STATE_DIR') or str(V2.parent / '.v2-state')
        return Path(root) / 'orchestrator'

    @staticmethod
    def store_path():
        return StatePaths.state_dir() / 'tasks.db'

    @staticmethod
    def principals_path():
        return StatePaths.state_dir() / 'principals.json'
