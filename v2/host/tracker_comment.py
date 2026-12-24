import json
import os
import re
import sys
from pathlib import Path
from typing import Protocol, TypedDict

from v2.host.chat_grants import ChatGrants
from v2.host.git_audit import AuditRules
from v2.host.git_projects import AtomicFile
from v2.host.tracker import HostProfile, KaitenReader, PreviewText, Refused, Tracker
from v2.host.tracker_protocols import CardReader
from v2.pilot.transport import ProviderError, SecretRedactor


class CommentWriter(CardReader, Protocol):
    def comment(self, card: int, text: str) -> None: ...


class KaitenComments(KaitenReader, CommentWriter):
    def comment(self, card: int, text: str) -> None:
        try:
            result = self.exchange('POST', f'/api/latest/cards/{card}/comments', {'text': text},
                                   {'Authorization': f'Bearer {self.token}'}, self.redactor, ProviderError)
        except ProviderError:
            raise Refused('Ответ Kaiten не получен. Проверьте карточку, автоматического повтора нет.') from None
        if result.get('card_id') != card or not result.get('id'):
            raise Refused('Проверьте комментарий в Kaiten. Повтор отключён.')


class CommentPreview(TypedDict):
    title: str
    status: str
    text: str
    revision: str


class Summary:
    def __init__(self, tracker: Tracker, writer: CommentWriter, journal: Path) -> None:
        self.tracker = tracker
        self.writer = writer
        self.journal = journal

    def prepare(self, alias: str, binding: str, message: str) -> CommentPreview:
        profile = self.tracker.profile
        if alias not in profile.cards or profile.binding(alias) != binding:
            raise Refused('Карточка не прикреплена или изменилась.')
        if (not message.strip() or len(message.encode()) > 8192
                or re.search(r'-----BEGIN |[<>]|(?:/home|/root|/Users)/|[0-9a-f]{40}', message, re.IGNORECASE)):
            raise Refused('Проверьте содержимое сводки. Предел 8 КиБ.')
        number = profile.cards[alias]
        card = self.tracker.reader.read(number)
        self.tracker.check_card(card, number)
        fields = self.tracker.text.fields({**card, 'description': message})
        status = profile.columns[str(card['column_id'])]
        text = fields['description']
        revision = ChatGrants.digest([binding, card, text, vars(profile)])
        return {'title': fields['title'], 'status': status, 'text': text, 'revision': revision}

    def publish(self, alias: str, binding: str, message: str, revision: str) -> None:
        current = self.prepare(alias, binding, message)
        if current['revision'] != revision:
            raise Refused('Карточка или итог изменились. Проверьте сводку заново.')
        text = current['text']
        key = ChatGrants.digest([binding, text])
        record = self.journal / (key + '.json')
        with AtomicFile.locked(self.journal / 'summary.lock'):
            if record.exists():
                raise Refused('Такой итог уже отправлялся. Проверьте карточку.')
            AtomicFile.write_json(record, {'state': 'sent'})
            self.writer.comment(self.tracker.profile.cards[alias], text)
            AtomicFile.write_json(record, {'state': 'confirmed'})


if __name__ == '__main__':
    try:
        root = Path(os.environ.get('V2_STATE_DIR') or Path(__file__).resolve().parents[2] / '.v2-state')
        store = HostProfile(root)
        settings = store.load()
        provider = KaitenComments(settings, SecretRedactor([settings.token]))
        cleaner = PreviewText(settings, AuditRules((), (), (), settings.token))
        service = Summary(Tracker(settings, provider, cleaner), provider, store.directory)
        payload = json.loads(sys.stdin.buffer.read(32769))
        params = payload['alias'], payload['binding'], payload['message']
        if sys.argv[1:] == ['preview']:
            print(json.dumps(service.prepare(*params), ensure_ascii=False))
        elif sys.argv[1:] == ['publish']:
            service.publish(*params, payload['revision'])
            print('{"confirmed":true}')
        else:
            raise Refused('Неизвестная команда.')
    except Refused as problem:
        sys.exit(str(problem))
    except (OSError, ValueError, TypeError, KeyError, AttributeError, RecursionError):
        sys.exit('Проверьте профиль Kaiten и формат сводки.')
