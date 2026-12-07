"""Модель: хостовый цикл Qwen через LiteLLM над сервисом задач.

Цикл (pilot.orchestrator.OrchestratorLoop) с контрактом задач: модель видит
только описания list_sessions, start_task и get_task, вызовы выполняет
шлюз в том же процессе. Адрес и ключ LiteLLM есть только здесь: сервис не
пропускает их в поручения (SensitiveText), в гостя уходит только поручение.
Доставкой цикл не занимается — это исполнитель (taskd.dispatcher), а
подтверждения — оператор (taskd.operator_cli).

    python3 -m taskd.loop --settings .v2-state/orchestrator/litellm.json \\
        --task 'Проверь …' --revision 'Исправь …'
    python3 -m taskd.loop --scripted --task '…' --revision '…'   # сценарная модель, без endpoint
"""

import argparse
import json
import secrets
import sys

from pilot.chat_providers import LiteLLMChatProvider
from pilot.fake_litellm import FakeLiteLLM
from pilot.litellm_client import ApiKey, LiteLLMEndpoint
from pilot.orchestrator import OrchestratorLoop
from pilot.provider_settings import ProviderSettings, SettingsError
from pilot.service import SensitiveText

from . import contract, paths
from .planner import TaskPlanner
from .policy import Principals
from .service import TaskService
from .store import TaskStore


class ServiceGateway:
    """Шлюз инструментов цикла к сервису в том же процессе."""

    def __init__(self, service, principal):
        self.service = service
        self.principal = principal

    def call(self, name, arguments):
        return self.service.call(self.principal, name, arguments)


class LoopCommand:
    """Командная строка хостового цикла Qwen."""

    @staticmethod
    def run(argv=None):
        parser = argparse.ArgumentParser(description='Хостовый цикл Qwen над сервисом задач Atrice')
        parser.add_argument('--settings', default=str(paths.StatePaths.state_dir() / 'litellm.json'))
        parser.add_argument('--principal', default='qwen-host')
        parser.add_argument('--task', required=True)
        parser.add_argument('--revision', default='')
        parser.add_argument('--mode', default='auto', choices=('auto', 'tools', 'schema'))
        parser.add_argument('--max-turns', type=int, default=60)
        parser.add_argument('--scripted', action='store_true',
                            help='сценарная модель: локальный подставной LiteLLM, корпоративный endpoint не нужен')
        arguments = parser.parse_args(argv)
        fake = None
        try:
            if arguments.scripted:
                provider, fake = LoopCommand.scripted_provider()
            else:
                provider = ProviderSettings.from_file(arguments.settings).build_provider()
        except (SettingsError, OSError, ValueError) as problem:
            print('Настройки модели не прочитаны: %s' % problem, file=sys.stderr)
            return 2
        try:
            return LoopCommand.execute(arguments, provider)
        finally:
            if fake is not None:
                fake.stop()

    @staticmethod
    def scripted_provider():
        """Подставной LiteLLM на 127.0.0.1 со сценарием TaskPlanner и случайным ключом."""
        key = 'sk-scripted-' + secrets.token_hex(8)
        fake = FakeLiteLLM(api_key=key).start()
        fake.planner = TaskPlanner(request_prefix='scripted-' + secrets.token_hex(4))
        endpoint = LiteLLMEndpoint(fake.url(prefix='/litellm/v1'), ApiKey(key), allow_loopback_http=True)
        return LiteLLMChatProvider(endpoint, 'corp-coder-large'), fake

    @staticmethod
    def execute(arguments, provider):
        service = TaskService(TaskStore(paths.StatePaths.store_path()),
                              Principals.load(paths.StatePaths.principals_path()),
                              SensitiveText(provider.sensitive_fragments()))
        loop = OrchestratorLoop(provider, ServiceGateway(service, arguments.principal), mode=arguments.mode,
                                max_turns=arguments.max_turns, contract=contract.TaskContract.build(),
                                observer=lambda event, detail: print('[%s] %s' % (event, detail), flush=True))
        report = loop.run(arguments.task, arguments.revision)
        print(json.dumps({'final': report.final, 'stopped': report.stopped, 'mode': report.mode,
                          'calls': len(report.calls), 'deviations': report.deviations}, ensure_ascii=False))
        return 0 if report.final and not report.stopped else 1


if __name__ == '__main__':
    sys.exit(LoopCommand.run())
