import argparse
import getpass
import hashlib
import json
import os
import re
import stat
import sys
import warnings
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from v2.host.git_audit import AuditRules
from v2.host.git_projects import AtomicFile
from v2.host.tracker_protocols import CardReader, ProfileWriter
from v2.pilot.service import TerminalSafeText
from v2.pilot.transport import JsonHttpsTransport, ProviderError, SecretRedactor


class Refused(Exception):
    pass


@dataclass(frozen=True)
class Profile:
    origin: str
    board_id: int
    cards: dict[str, int]
    columns: dict[str, str]
    aliases: dict[str, str]
    token: str = field(repr=False)

    @staticmethod
    def positive(number: object) -> bool:
        return type(number) is int and number > 0

    @staticmethod
    def mapping(value: object) -> bool:
        return isinstance(value, dict) and all(
            isinstance(key, str) and key.strip() and isinstance(alias, str)
            and re.fullmatch(r'[a-z][a-z0-9_-]{0,62}', alias)
            for key, alias in value.items()
        )

    @classmethod
    def parse(cls, raw: dict[str, Any], token: str) -> 'Profile':
        if not isinstance(raw, dict) or set(raw) != {'origin', 'board_id', 'cards', 'columns', 'aliases'}:
            raise Refused('Проверьте поля профиля Kaiten.')
        profile = cls(**raw, token=token)
        profile.check_connection()
        profile.check_scope()
        return profile

    def check_connection(self) -> None:
        if not isinstance(self.origin, str) or not re.fullmatch(
            r'https://[a-zA-Z0-9.-]+(?::[0-9]{1,5})?', self.origin
        ) or urlsplit(self.origin).port == 0:
            raise Refused('Укажите HTTPS-адрес без пути и учётных данных.')
        if not isinstance(self.token, str) or not re.fullmatch(r'[!-~]{1,4096}', self.token):
            raise Refused('Токен отсутствует или некорректен.')

    def binding(self, alias: str) -> str:
        identity = [self.origin, self.board_id, self.cards[alias]]
        return hashlib.sha256(json.dumps(identity).encode()).hexdigest()

    def check_scope(self) -> None:
        if not self.positive(self.board_id) or not isinstance(self.cards, dict) or not self.cards or not all(
            re.fullmatch(r'task-[a-z0-9-]{1,48}', name) and self.positive(number)
            for name, number in self.cards.items()
        ) or len(set(self.cards.values())) != len(self.cards):
            raise Refused('Нужны номер доски и уникальные карточки с алиасами task-*.')
        if not self.mapping(self.aliases) or not self.columns or not self.mapping(self.columns) or not all(
            re.fullmatch(r'[1-9][0-9]*', key) for key in self.columns
        ):
            raise Refused('Проверьте сопоставления колонок и алиасы.')


class HostProfile(ProfileWriter):
    @staticmethod
    def read_json(path: Path, limit: int) -> dict[str, Any]:
        with path.open('rb') as source:
            data = source.read(limit + 1)
        if len(data) > limit:
            raise Refused('Превышен размер профиля Kaiten.')
        return json.loads(data)

    def __init__(self, state: Path) -> None:
        self.directory = state / 'tracker'
        self.path = self.directory / 'kaiten.json'

    @staticmethod
    def check_private(path: Path, directory: bool) -> None:
        info = path.lstat()
        expected = stat.S_ISDIR if directory else stat.S_ISREG
        if not expected(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
            raise Refused('Нужен приватный каталог 0700 и обычный файл профиля 0600 владельца.')

    def configure(self, settings: Path, token: str) -> None:
        raw = self.read_json(settings, 65536)
        Profile.parse(raw, token)
        self.directory.mkdir(mode=0o700, parents=True, exist_ok=True)
        self.check_private(self.directory, True)
        AtomicFile.write_json(self.path, {'settings': raw, 'token': token})

    def load(self) -> Profile:
        self.check_private(self.directory, True)
        self.check_private(self.path, False)
        data = self.read_json(self.path, 1048576)
        return Profile.parse(data['settings'], data['token'])


class KaitenReader(JsonHttpsTransport, CardReader):
    def __init__(self, profile: Profile, redactor: SecretRedactor) -> None:
        super().__init__(profile.origin, timeout=15, label='Kaiten')
        self.token = profile.token
        self.redactor = redactor

    def read(self, card_id: int) -> dict[str, Any]:
        try:
            return self.exchange(
                'GET', f'/api/latest/cards/{card_id}', None, {'Authorization': f'Bearer {self.token}'},
                self.redactor, ProviderError,
            )
        except ProviderError as error:
            raise Refused(f'Не удалось получить карточку Kaiten ({error.status}).') from None


class PreviewText:
    CONTACTS = (
        (re.compile(r'(?i)(?:https?://|www\.)[^\s<>]+'), '[ссылка]'),
        (re.compile(r'(?<![\w.+-])[\w.+-]+@[\w.-]+'), '[почта]'),
        (re.compile(r'(?<!\w)\+?\d(?:[ ()-]*\d){9,14}(?!\w)'), '[телефон]'),
        (re.compile(r'(?<![\w.])(?:\d{1,3}\.){3}\d{1,3}(?![\w.])'), '[адрес]'),
        (re.compile(r'(?i)(?<![\w./-])(?:[\w-]+\.)+[a-zа-я]{2,}(?:/[^\s]*)?'), '[домен]'),
        (re.compile(r'(?<!\w)@[\w.-]+'), '[пользователь]'),
    )
    SECRET = re.compile(r'(?i)\b(?:bearer\s+|(?:password|пароль|token|api[_-]?key|secret)\s*[:=])')

    def __init__(self, profile: Profile, audit: AuditRules) -> None:
        self.audit = audit
        self.names = {name.casefold(): alias for name, alias in profile.aliases.items()}
        for name, number in profile.cards.items():
            self.names[f'#{number}'] = f'#{name}'

    def fields(self, card: dict[str, Any]) -> dict[str, str]:
        names = self.names.copy()
        for person in (card.get('owner'), card.get('responsible'), *(card.get('members') or [])):
            if isinstance(person, dict) and isinstance(person.get('full_name'), str) and person['full_name'].strip():
                names.setdefault(person['full_name'].casefold(), '[пользователь]')
        pattern = re.compile(
            r'(?<!\w)(?:' + '|'.join(re.escape(key) for key in sorted(names, key=len, reverse=True)) + r')(?!\w)',
            re.IGNORECASE,
        )

        fields = {'title': card['title'], 'description': card.get('description')}
        if fields['description'] is None:
            fields['description'] = ''
        return {
            key: pattern.sub(lambda match: names[match[0].casefold()], self.clean(value))
            for key, value in fields.items()
        }

    def clean(self, value: str) -> str:
        if not isinstance(value, str) or len(value) > 65536 or not TerminalSafeText.acceptable(value) or (
            re.search(r'[\ud800-\udfff]', value)
        ):
            raise Refused('Текст карточки требует ручной проверки.')
        if self.audit.matches(value) or self.SECRET.search(value):
            raise Refused('Возможный секрет в тексте. Предпросмотр заблокирован.')
        for pattern, replacement in self.CONTACTS:
            value = pattern.sub(replacement, value)
        return value


class Tracker:
    def __init__(self, profile: Profile, reader: CardReader, text: PreviewText) -> None:
        self.profile = profile
        self.reader = reader
        self.text = text

    def preview(self, alias: str) -> dict[str, str]:
        card_id = self.profile.cards.get(alias)
        if card_id is None:
            raise Refused('Карточка не разрешена.')
        card = self.reader.read(card_id)
        self.check_card(card, card_id)
        return {
            'id': alias,
            'status': self.profile.columns[str(card['column_id'])],
            **self.text.fields(card),
        }

    def check_card(self, card: dict[str, Any], card_id: int) -> None:
        expected = {'id': card_id, 'board_id': self.profile.board_id}
        if not all(Profile.positive(card.get(k)) and card[k] == v for k, v in expected.items()) or (
            not Profile.positive(card.get('column_id')) or str(card['column_id']) not in self.profile.columns
            or card.get('archived') is not False or card.get('condition', 1) != 1
        ):
            raise Refused('Карточка вне разрешённой области или недоступна.')


class Command:
    def __init__(self, store: ProfileWriter) -> None:
        self.store = store

    def configure(self, settings: Path, fd: int | None) -> None:
        self.store.configure(settings, self.token(fd))

    @staticmethod
    def token(fd: int | None) -> str:
        if fd is not None:
            with os.fdopen(os.dup(fd), encoding='utf-8') as stream:
                return stream.readline(4098).rstrip('\r\n')
        with warnings.catch_warnings():
            warnings.simplefilter('error', getpass.GetPassWarning)
            return getpass.getpass('Токен Kaiten: ')


class Application:
    @staticmethod
    def configure(store: HostProfile, args: argparse.Namespace) -> None:
        Command(store).configure(args.settings, args.token_fd)

    @staticmethod
    def preview(store: HostProfile, args: argparse.Namespace) -> None:
        profile = store.load()
        audit = AuditRules((), (), (), profile.token)
        reader = KaitenReader(profile, SecretRedactor([profile.token]))
        tracker = Tracker(profile, reader, PreviewText(profile, audit))
        card = tracker.preview(args.alias)
        if args.operation == 'binding':
            card['binding'] = profile.binding(args.alias)
        print(json.dumps(card, ensure_ascii=False))

    @staticmethod
    def catalog(store: HostProfile, args: argparse.Namespace) -> None:
        print(json.dumps(sorted(store.load().cards)))

    @staticmethod
    def run() -> int:
        parser = argparse.ArgumentParser(description='Хостовый предпросмотр карточки Kaiten')
        commands = parser.add_subparsers(dest='operation', required=True)
        configure = commands.add_parser('configure', help='Сохранить профиль на хосте')
        configure.add_argument('settings', type=Path)
        configure.add_argument('--token-fd', type=int)
        configure.set_defaults(handler=Application.configure)
        preview = commands.add_parser('preview', help='Показать очищенную карточку')
        preview.add_argument('alias')
        preview.set_defaults(handler=Application.preview)
        catalog = commands.add_parser('catalog', help='Алиасы разрешённых карточек')
        catalog.set_defaults(handler=Application.catalog)
        binding = commands.add_parser('binding', help='Проверить привязку карточки')
        binding.add_argument('alias')
        binding.set_defaults(handler=Application.preview)
        args = parser.parse_args()
        root = Path(os.environ.get('V2_STATE_DIR') or Path(__file__).resolve().parents[2] / '.v2-state')
        store = HostProfile(root)
        try:
            args.handler(store, args)
            return 0
        except Refused as error:
            print(error, file=sys.stderr)
        except (OSError, ValueError, TypeError, KeyError, RecursionError, getpass.GetPassWarning, EOFError):
            print('Проверьте профиль Kaiten и формат ответа сервера.', file=sys.stderr)
        return 1


if __name__ == '__main__':
    sys.exit(Application.run())
