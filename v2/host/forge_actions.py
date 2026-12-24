import http.client
from pathlib import Path
from typing import Protocol

from chat_grants import ChatGrants
from forge_snapshot import Discussion, Forge, Projection, Snapshot
from git_projects import AtomicFile, SettingsRefused


class SnapshotReader(Protocol):
    def snapshot(self) -> Snapshot: ...


class Publication:
    def __init__(self, source: Forge, reader: SnapshotReader, projection: Projection, journal: Path,
                 number: int, grant: str) -> None:
        self.source = source
        self.reader = reader
        self.projection = projection
        self.journal = journal
        self.number = number
        self.grant = grant

    @staticmethod
    def present(thread: Discussion, text: str) -> bool:
        return text in thread.bodies if text else thread.resolved

    def target(self, before: Snapshot, revision: str, index: int) -> Discussion:
        current = self.projection.public(before, self.grant)
        invalid = (
            (before.partial or before.state not in ('open', 'opened') or current['revision'] != revision,
             'Снимок устарел или неполон. Проверьте обсуждение ещё раз.'),
            (type(index) is not int or not 1 <= index <= len(before.discussions), 'Неизвестный пункт.'),
        )
        for forbidden, reason in invalid:
            if forbidden:
                raise SettingsRefused(reason)
        thread = before.discussions[index - 1]
        if thread.outdated or thread.resolved or not thread.key or not current['entries'][index - 1]['text']:
            raise SettingsRefused('Пункт недоступен для этого действия.')
        return thread

    def execute(self, revision: str, index: int, text: str, resolve: bool) -> str:
        if type(resolve) is not bool or not isinstance(text, str) or resolve == bool(text.strip()):
            raise SettingsRefused('Проверьте действие и текст ответа.')
        if (resolve and text) or len(text) > 3000 or (text and not self.projection.allowed(text)):
            raise SettingsRefused('Проверьте содержимое ответа.')
        before = self.reader.snapshot()
        thread = self.target(before, revision, index)
        if self.present(thread, text):
            return 'Такой ответ уже есть в обсуждении.'
        nonce = ChatGrants.digest([self.number, thread.key, before.head, text, resolve])
        record = self.journal / (nonce + '.json')
        if record.exists():
            raise SettingsRefused('Этот запрос уже отправлялся. Проверьте результат у провайдера.')
        AtomicFile.write_json(record, {'state': 'sent'})
        try:
            self.source.publish(self.number, thread.key, text)
        except (OSError, ValueError, http.client.HTTPException, SettingsRefused):
            pass
        after = self.reader.snapshot()
        result = next((item for item in after.discussions if item.key == thread.key), None)
        if after.partial or after.head != before.head or not result or not self.present(result, text):
            raise SettingsRefused('Итог не подтверждён. Проверьте провайдера. Автоповтора нет.')
        AtomicFile.write_json(record, {'state': 'confirmed'})
        return 'Закрытие подтверждено.' if resolve else 'Ответ найден в обсуждении.'
