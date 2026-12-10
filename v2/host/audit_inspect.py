"""Разбор нетекстовых версий файлов для аудита публикации: TTF/OTF/TTC, PNG, ICO, DOCX.

Запускается хостовым аудитом (git_audit.py) в отдельном процессе с лимитами
памяти, времени и дескрипторов: содержимое недоверенное (в том числе push
гостя). Режим --serve: один процесс на запуск аудита разбирает версии по
очереди. Запрос — 8 байт длины, 8 байт номера и сама версия; ответ — 8 байт
длины и JSON с тем же номером. Перед каждой версией процесс поднимает себе
мягкий лимит процессорного времени ровно на один файл. Режим --inspect —
одна версия из stdin, ответ JSON:

    {"kind": ..., "texts": [{"part", "text"}], "skips": [{"code", "part", "detail"}],
     "extraRules": [[part, rule]], "facts": {...}}

Тексты (метаданные, текст частей, распакованные потоки, строки по всему
файлу) аудит проверяет своими правилами. Пропуски блокируют публикацию:

- видимое содержимое (пиксели PNG и ICO, картинки внутри DOCX) — visual-review;
- неподдерживаемые форматы и вложения — unsupported;
- повреждённые файлы — parse-error;
- зашифрованные — encrypted;
- данные после конца формата — trailing-data;
- макросы и встроенные объекты — active-content;
- превышение лимитов — limit-exceeded.

Обхода блокировки модуль не даёт.
"""

import hashlib
import io
import json
import re
import resource
import struct
import sys
import zipfile
import zlib
from dataclasses import asdict, dataclass, field
from typing import Protocol
from xml.etree import ElementTree


@dataclass(frozen=True)
class Limits:
    max_stream: int = 16 * 1024 * 1024      # один распакованный поток или часть архива
    max_inflated: int = 64 * 1024 * 1024    # сумма распакованного на версию файла
    max_ratio: int = 200                    # степень сжатия частей больше 1 МиБ
    max_entries: int = 2000                 # частей в архиве
    max_items: int = 20000                  # чанков, записей, картинок значка
    max_depth: int = 4                      # вложенность контейнеров
    min_run: int = 4                        # минимальная длина строки при поиске строк


class Refused(Exception):
    def __init__(self, code: str, detail: str) -> None:
        super().__init__(detail)
        self.code = code
        self.detail = detail


@dataclass(frozen=True)
class Text:
    part: str
    text: str


@dataclass(frozen=True)
class Skip:
    code: str
    part: str
    detail: str
    digest: str = ''    # для visual-review: SHA-256 проверяемой картинки (части или всего файла)


@dataclass
class Inspection:
    kind: str
    texts: list[Text] = field(default_factory=list)
    skips: list[Skip] = field(default_factory=list)
    extra_rules: list[tuple[str, str]] = field(default_factory=list)
    facts: dict[str, object] = field(default_factory=dict)

    def merge(self, other: 'Inspection', prefix: str) -> None:
        self.texts += [Text(f'{prefix}/{item.part}' if item.part else prefix, item.text) for item in other.texts]
        self.skips += [Skip(item.code, f'{prefix}/{item.part}' if item.part else prefix, item.detail, item.digest)
                       for item in other.skips]
        self.extra_rules += [(f'{prefix}/{part}', rule) for part, rule in other.extra_rules]

    def to_json(self) -> dict[str, object]:
        return {'kind': self.kind, 'texts': [asdict(item) for item in self.texts],
                'skips': [asdict(item) for item in self.skips], 'extraRules': self.extra_rules, 'facts': self.facts}


class Budget:
    """Общий счётчик распакованных байтов и элементов на одну версию файла."""

    def __init__(self, limits: Limits) -> None:
        self.limits = limits
        self.inflated = 0
        self.items = 0

    def item(self) -> None:
        self.items += 1
        if self.items > self.limits.max_items:
            raise Refused('limit-exceeded', f'больше {self.limits.max_items} элементов структуры')

    def inflate(self, data: bytes) -> bytes:
        stream = zlib.decompressobj()
        try:
            result = stream.decompress(data, self.limits.max_stream + 1)
        except zlib.error as error:
            raise Refused('parse-error', f'сжатый поток повреждён: {error}') from None
        if len(result) > self.limits.max_stream or stream.unconsumed_tail:
            raise Refused('limit-exceeded', 'распакованный поток больше лимита')
        if len(result) > 1024 * 1024 and len(result) > self.limits.max_ratio * len(data):
            raise Refused('limit-exceeded', 'слишком высокая степень сжатия')
        self.account(len(result))
        return result

    def account(self, size: int) -> None:
        self.inflated += size
        if self.inflated > self.limits.max_inflated:
            raise Refused('limit-exceeded', 'распаковано больше лимита на версию файла')


# Строки в несжатых байтах: UTF-8 и UTF-16 (латиница и кириллица).
STRING_RUNS = (
    ('utf-8', rb'(?:[\x20-\x7e\t]|[\xc2-\xf4][\x80-\xbf]{1,3}){%d,}'),
    ('utf-16-le', rb'(?:[\x20-\x7e]\x00|[\x00-\xff]\x04){%d,}'),
    ('utf-16-be', rb'(?:\x00[\x20-\x7e]|\x04[\x00-\xff]){%d,}'),
)
# Форматы, которые разбирает BlobInspector (по сигнатуре содержимого, не по расширению).
SUPPORTED = frozenset({'png', 'ico', 'font', 'zip'})
# DOCX: запрещённые объявления XML, текстовые части, активное содержимое.
XML_DECLARATIONS = re.compile(rb'<!\s*(?:DOCTYPE|ENTITY)', re.IGNORECASE)
TEXT_PARTS = ('.xml', '.rels')
ACTIVE_PARTS = re.compile(r'(?:^|/)(?:vbaProject\.bin|vbaData\.xml)$|/(?:embeddings|activeX)/', re.IGNORECASE)
# Протокол --serve: запрос (длина, номер) и ответ (длина).
FRAME = struct.Struct('>QQ')
RESPONSE = struct.Struct('>Q')


class BlobInspector:
    """Разбор одной версии файла: определение формата, TTF/OTF/TTC, PNG, ICO,
    DOCX, поиск строк и извлечение проверяемой картинки."""

    @staticmethod
    def string_runs(data: bytes, part: str, limits: Limits) -> list[Text]:
        """Строки в несжатых байтах — страховка поверх разбора структуры."""
        found = []
        for encoding, template in STRING_RUNS:
            runs = [match.group().decode(encoding, errors='replace')
                    for match in re.finditer(template % limits.min_run, data)]
            if runs:
                found.append(Text(f'{part}#strings-{encoding}' if part else f'#strings-{encoding}', '\n'.join(runs)))
        return found

    @staticmethod
    def detect(data: bytes) -> str:
        """Формат по сигнатуре: первая подходящая стратегия FormatSignatures."""
        return next((rule.kind for rule in FormatSignatures.ORDER if rule.matches(data)), 'binary')

    @staticmethod
    def inspect_png(data: bytes, limits: Limits, budget: Budget) -> Inspection:
        result = Inspection('png')
        position = 8
        seen_end = False
        while position < len(data):
            if position + 12 > len(data):
                raise Refused('parse-error', 'обрезанный чанк PNG')
            length, kind = struct.unpack('>I4s', data[position:position + 8])
            end = position + 12 + length
            if end > len(data):
                raise Refused('parse-error', 'чанк PNG выходит за конец файла')
            chunk = data[position + 8:position + 8 + length]
            if struct.unpack('>I', data[end - 4:end])[0] != zlib.crc32(kind + chunk) & 0xFFFFFFFF:
                raise Refused('parse-error', 'неверная контрольная сумма чанка PNG')
            budget.item()
            if PngChunks.handler(kind).handle(PngChunk(kind, chunk, end, data), result, limits, budget):
                seen_end = True
                break
            position = end
        if not seen_end:
            raise Refused('parse-error', 'нет чанка IEND')
        result.skips.append(Skip('visual-review', 'pixels', 'видимое содержимое картинки не проверяется автоматически',
                                 hashlib.sha256(data).hexdigest()))
        return result

    @staticmethod
    def exif_has_gps(data: bytes) -> bool:
        """Есть ли в IFD0 указатель на GPS IFD (тег 0x8825)."""
        if data[:2] not in (b'II', b'MM') or len(data) < 8:
            return False
        order = '<' if data[:2] == b'II' else '>'
        offset = struct.unpack(order + 'I', data[4:8])[0]
        if offset + 2 > len(data):
            return False
        count = struct.unpack(order + 'H', data[offset:offset + 2])[0]
        for index in range(min(count, 512)):
            start = offset + 2 + 12 * index
            if start + 2 > len(data):
                break
            if struct.unpack(order + 'H', data[start:start + 2])[0] == 0x8825:
                return True
        return False

    @staticmethod
    def inspect_ico(data: bytes, limits: Limits, budget: Budget, depth: int) -> Inspection:
        result = Inspection('ico')
        count = struct.unpack('<H', data[4:6])[0]
        if 6 + 16 * count > len(data):
            raise Refused('parse-error', 'каталог ICO обрезан')
        end_of_images = 6 + 16 * count
        for index in range(count):
            budget.item()
            _, _, _, _, _, _, size, offset = struct.unpack('<BBBBHHII', data[6 + 16 * index:22 + 16 * index])
            if offset < 6 + 16 * count or offset + size > len(data):
                raise Refused('parse-error', 'картинка ICO выходит за пределы файла')
            end_of_images = max(end_of_images, offset + size)
            image = data[offset:offset + size]
            if BlobInspector.detect(image) == 'png':
                result.merge(BlobInspector.inspect_blob(image, limits, budget, depth + 1), f'image{index}')
            elif image[:4] != struct.pack('<I', 40):
                result.skips.append(Skip('unsupported', f'image{index}', 'картинка значка не PNG и не BMP'))
        if end_of_images != len(data):
            result.skips.append(Skip('trailing-data', '', f'{len(data) - end_of_images} байт вне картинок значка'))
        result.skips.append(Skip('visual-review', 'pixels', 'видимое содержимое значка не проверяется автоматически',
                                 hashlib.sha256(data).hexdigest()))
        return result

    @staticmethod
    def inspect_font(data: bytes, limits: Limits, budget: Budget) -> Inspection:
        result = Inspection('font')
        offsets = [0]
        if data[:4] == b'ttcf':
            if len(data) < 12:
                raise Refused('parse-error', 'заголовок коллекции шрифтов обрезан')
            count = struct.unpack('>I', data[8:12])[0]
            if not 0 < count <= 256 or 12 + 4 * count > len(data):
                raise Refused('parse-error', 'заголовок коллекции шрифтов повреждён')
            offsets = list(struct.unpack(f'>{count}I', data[12:12 + 4 * count]))
        for index, base in enumerate(offsets):
            if base + 12 > len(data):
                raise Refused('parse-error', 'шрифт обрезан')
            count = struct.unpack('>H', data[base + 4:base + 6])[0]
            if count > 512 or base + 12 + 16 * count > len(data):
                raise Refused('parse-error', 'каталог таблиц шрифта повреждён')
            for table in range(count):
                budget.item()
                tag, _, offset, length = struct.unpack('>4sIII', data[base + 12 + 16 * table:base + 28 + 16 * table])
                if offset + length > len(data):
                    raise Refused('parse-error', 'таблица шрифта выходит за пределы файла')
                if tag == b'name':
                    result.texts += BlobInspector.font_names(data[offset:offset + length], f'font{index}/name', budget)
        result.texts += BlobInspector.string_runs(data, '', limits)
        return result

    @staticmethod
    def font_names(table: bytes, part: str, budget: Budget) -> list[Text]:
        if len(table) < 6:
            raise Refused('parse-error', 'таблица name обрезана')
        _, count, storage = struct.unpack('>HHH', table[:6])
        texts = []
        for index in range(count):
            budget.item()
            record = table[6 + 12 * index:18 + 12 * index]
            if len(record) < 12:
                raise Refused('parse-error', 'запись name обрезана')
            platform, _, _, name_id, length, offset = struct.unpack('>HHHHHH', record)
            raw = table[storage + offset:storage + offset + length]
            if len(raw) != length:
                raise Refused('parse-error', 'строка name выходит за пределы таблицы')
            text = raw.decode('utf-16-be', errors='replace') if platform in (0, 3) else raw.decode('mac_roman')
            texts.append(Text(f'{part}:{name_id}', text))
        return texts

    @staticmethod
    def inspect_docx(data: bytes, limits: Limits, budget: Budget, depth: int) -> Inspection:
        try:
            archive = zipfile.ZipFile(io.BytesIO(data))
            entries = archive.infolist()
        except (zipfile.BadZipFile, ValueError, struct.error, NotImplementedError) as error:
            raise Refused('parse-error', f'архив не разбирается: {error}') from None
        names = {entry.filename for entry in entries}
        if '[Content_Types].xml' not in names or 'word/document.xml' not in names:
            return Inspection('zip', skips=[Skip('unsupported', '', 'проверяются только документы DOCX')])
        result = Inspection('docx')
        if len(entries) > limits.max_entries:
            raise Refused('limit-exceeded', f'больше {limits.max_entries} частей архива')
        if len(names) != len(entries):
            raise Refused('parse-error', 'повторяющиеся имена частей архива')
        if min(entry.header_offset for entry in entries) != 0:
            result.skips.append(Skip('trailing-data', '', 'данные перед первой частью архива'))
        end = data.rfind(b'PK\x05\x06')
        if end < 0 or end + 22 > len(data) or end + 22 + struct.unpack('<H', data[end + 20:end + 22])[0] != len(data):
            result.skips.append(Skip('trailing-data', '', 'данные после конца архива'))
        result.texts.append(Text('zip:names', '\n'.join(sorted(names))))
        if archive.comment:
            result.texts.append(Text('zip:comment', archive.comment.decode('utf-8', errors='replace')))
        for entry in entries:
            budget.item()
            part = entry.filename
            if part.endswith('/'):
                continue
            if entry.flag_bits & 0x1:
                result.skips.append(Skip('encrypted', part, 'часть архива зашифрована'))
                continue
            if entry.compress_type not in (zipfile.ZIP_STORED, zipfile.ZIP_DEFLATED):
                result.skips.append(Skip('unsupported', part, f'метод сжатия {entry.compress_type}'))
                continue
            if entry.file_size > limits.max_stream:
                raise Refused('limit-exceeded', 'часть архива больше лимита')
            if entry.file_size > 1024 * 1024 and entry.file_size > limits.max_ratio * max(entry.compress_size, 1):
                raise Refused('limit-exceeded', 'слишком высокая степень сжатия части архива')
            try:
                with archive.open(entry) as stream:
                    content = stream.read(limits.max_stream + 1)
            except (zipfile.BadZipFile, zlib.error, EOFError) as error:
                raise Refused('parse-error', f'часть архива повреждена: {type(error).__name__}') from None
            if len(content) > limits.max_stream:
                raise Refused('limit-exceeded', 'часть архива больше заявленного размера')
            budget.account(len(content))
            DocxParts.handler(part).handle(part, content, result, limits, budget, depth)
        return result

    @staticmethod
    def xml_texts(content: bytes, part: str) -> list[Text]:
        """Сырой XML (атрибуты: авторы правок, ссылки) и склеенный текст абзацев:
        маркер, разбитый на несколько прогонов w:t, после склейки виден целиком."""
        if XML_DECLARATIONS.search(content):
            raise Refused('parse-error', f'{part}: объявления DOCTYPE или ENTITY не допускаются')
        try:
            root = ElementTree.fromstring(content)
        except ElementTree.ParseError as error:
            raise Refused('parse-error', f'{part}: XML не разбирается: {error}') from None
        paragraphs = [''.join(element.itertext()) for element in root.iter() if element.tag.endswith('}p')]
        joined = '\n'.join(paragraphs) if paragraphs else ''.join(root.itertext())
        return [Text(part, content.decode('utf-8', errors='replace')), Text(f'{part}#text', joined)]

    @staticmethod
    def inspect_blob(data: bytes, limits: Limits = Limits(), budget: Budget | None = None,
                     depth: int = 0) -> Inspection:
        """Разбор одной версии файла; ошибки разбора превращаются в пропуск."""
        budget = budget or Budget(limits)
        kind = BlobInspector.detect(data)
        if depth > limits.max_depth:
            return Inspection(kind, skips=[Skip('limit-exceeded', '', 'слишком глубокая вложенность')])
        rule = FormatSignatures.rule(kind)
        if rule is None:
            # Неподдерживаемое вложение: строки проверяются, но версия блокируется.
            return Inspection(kind, texts=BlobInspector.string_runs(data, '', limits),
                              skips=[Skip('unsupported', '', 'формат не поддерживается проверкой')])
        try:
            return rule.inspect(data, limits, budget, depth)
        except Refused as refused:
            return Inspection(kind, texts=BlobInspector.string_runs(data, '', limits),
                              skips=[Skip(refused.code, '', refused.detail)])
        except (struct.error, IndexError, UnicodeDecodeError, ValueError, LookupError) as error:
            return Inspection(kind, texts=BlobInspector.string_runs(data, '', limits),
                              skips=[Skip('parse-error', '', type(error).__name__)])

    @staticmethod
    def extract_part(data: bytes, part: str, limits: Limits = Limits()) -> bytes | None:
        """Байты проверяемой картинки по имени части из отчёта аудита: «pixels» —
        весь файл, «word/media/image1.png/pixels» — часть DOCX, «image0/pixels» —
        картинка значка. None, если такой части нет."""
        if not part.endswith('pixels'):
            return None
        path = part[:-len('pixels')].rstrip('/')
        for _ in range(limits.max_depth + 1):
            if not path:
                return data
            kind = BlobInspector.detect(data)
            if kind == 'zip':
                try:
                    archive = zipfile.ZipFile(io.BytesIO(data))
                    names = sorted((name for name in archive.namelist()
                                    if path == name or path.startswith(name + '/')), key=len, reverse=True)
                    if not names:
                        return None
                    entry = archive.getinfo(names[0])
                    if entry.flag_bits & 0x1 or entry.file_size > limits.max_stream:
                        return None
                    with archive.open(entry) as stream:
                        data = stream.read(limits.max_stream + 1)
                except (zipfile.BadZipFile, ValueError, struct.error, zlib.error, EOFError, NotImplementedError):
                    return None
                if len(data) > limits.max_stream:
                    return None
                path = path[len(names[0]):].lstrip('/')
            elif kind == 'ico':
                head, _, path = path.partition('/')
                match = re.fullmatch(r'image(\d{1,3})', head)
                count = struct.unpack('<H', data[4:6])[0]
                if not match or int(match[1]) >= count or 22 + 16 * int(match[1]) > len(data):
                    return None
                index = int(match[1])
                size, offset = struct.unpack('<II', data[14 + 16 * index:22 + 16 * index])
                if offset + size > len(data):
                    return None
                data = data[offset:offset + size]
            else:
                return None
        return None


# Выбор формата по сигнатуре.

class FormatRule(Protocol):
    """Правило формата: имя, проверка сигнатуры и разбор версии файла."""

    kind: str

    def matches(self, data: bytes) -> bool:
        ...

    def inspect(self, data: bytes, limits: Limits, budget: Budget, depth: int) -> Inspection:
        ...


class PngSignature:
    kind = 'png'

    def matches(self, data: bytes) -> bool:
        return data.startswith(b'\x89PNG\r\n\x1a\n')

    def inspect(self, data: bytes, limits: Limits, budget: Budget, depth: int) -> Inspection:
        return BlobInspector.inspect_png(data, limits, budget)


class IcoSignature:
    kind = 'ico'

    def matches(self, data: bytes) -> bool:
        return data[:4] == b'\x00\x00\x01\x00' and len(data) >= 6 and 0 < struct.unpack('<H', data[4:6])[0] <= 256

    def inspect(self, data: bytes, limits: Limits, budget: Budget, depth: int) -> Inspection:
        return BlobInspector.inspect_ico(data, limits, budget, depth)


class FontSignature:
    kind = 'font'

    def matches(self, data: bytes) -> bool:
        return data[:4] in (b'\x00\x01\x00\x00', b'OTTO', b'true', b'ttcf')

    def inspect(self, data: bytes, limits: Limits, budget: Budget, depth: int) -> Inspection:
        return BlobInspector.inspect_font(data, limits, budget)


class ZipSignature:
    kind = 'zip'

    def matches(self, data: bytes) -> bool:
        return data.startswith(b'PK\x03\x04')

    def inspect(self, data: bytes, limits: Limits, budget: Budget, depth: int) -> Inspection:
        return BlobInspector.inspect_docx(data, limits, budget, depth)


class FormatSignatures:
    """Правила определения формата; применяется первое подходящее по порядку ORDER."""

    ORDER: tuple[FormatRule, ...] = (PngSignature(), IcoSignature(), FontSignature(), ZipSignature())

    @classmethod
    def rule(cls, kind: str) -> FormatRule | None:
        """Правило разбора определённого формата; None — формат не поддерживается."""
        return next((rule for rule in cls.ORDER if rule.kind == kind), None)


# Чанки PNG.

@dataclass(frozen=True)
class PngChunk:
    """Чанк PNG после проверки границ и CRC: тип, данные, конец чанка в файле, весь файл."""

    kind: bytes
    data: bytes
    end: int
    file: bytes


class ChunkRule(Protocol):
    """Обработчик чанка PNG. True — поток чанков закончен (IEND)."""

    def handle(self, chunk: PngChunk, result: Inspection, limits: Limits, budget: Budget) -> bool:
        ...


class HeaderChunk:
    def handle(self, chunk: PngChunk, result: Inspection, limits: Limits, budget: Budget) -> bool:
        if len(chunk.data) >= 8:
            result.facts.update(zip(('width', 'height'), struct.unpack('>II', chunk.data[:8])))
        return False


class TextChunk:
    def handle(self, chunk: PngChunk, result: Inspection, limits: Limits, budget: Budget) -> bool:
        key, _, value = chunk.data.partition(b'\0')
        result.texts.append(Text(f'tEXt:{key.decode("latin-1")}', value.decode('latin-1')))
        return False


class CompressedTextChunk:
    def handle(self, chunk: PngChunk, result: Inspection, limits: Limits, budget: Budget) -> bool:
        key, _, rest = chunk.data.partition(b'\0')
        result.texts.append(Text(f'zTXt:{key.decode("latin-1")}', budget.inflate(rest[1:]).decode('latin-1')))
        return False


class InternationalTextChunk:
    def handle(self, chunk: PngChunk, result: Inspection, limits: Limits, budget: Budget) -> bool:
        key, _, rest = chunk.data.partition(b'\0')
        compressed = rest[:1] == b'\x01'
        language, _, rest = rest[2:].partition(b'\0')
        translated, _, value = rest.partition(b'\0')
        value = budget.inflate(value) if compressed else value
        result.texts.append(Text(f'iTXt:{key.decode("latin-1")}', '\n'.join(
            item.decode('utf-8', errors='replace') for item in (language, translated, value))))
        return False


class ColorProfileChunk:
    def handle(self, chunk: PngChunk, result: Inspection, limits: Limits, budget: Budget) -> bool:
        profile, _, rest = chunk.data.partition(b'\0')
        result.texts.append(Text('iCCP:name', profile.decode('latin-1')))
        result.texts += BlobInspector.string_runs(budget.inflate(rest[1:]), 'iCCP:profile', limits)
        return False


class ExifChunk:
    def handle(self, chunk: PngChunk, result: Inspection, limits: Limits, budget: Budget) -> bool:
        result.texts += BlobInspector.string_runs(chunk.data, 'eXIf', limits)
        if BlobInspector.exif_has_gps(chunk.data):
            result.extra_rules.append(('eXIf', 'image-location'))
        return False


class EndChunk:
    def handle(self, chunk: PngChunk, result: Inspection, limits: Limits, budget: Budget) -> bool:
        if chunk.end != len(chunk.file):
            result.skips.append(Skip('trailing-data', 'IEND', f'{len(chunk.file) - chunk.end} байт после IEND'))
        return True


class AncillaryChunk:
    """Вспомогательный чанк без своего обработчика: проверка поиском строк."""

    def handle(self, chunk: PngChunk, result: Inspection, limits: Limits, budget: Budget) -> bool:
        result.texts += BlobInspector.string_runs(chunk.data, f'chunk:{chunk.kind.decode("latin-1")}', limits)
        return False


class CriticalChunk:
    """Критический чанк без текста (IDAT, PLTE и другие): пропускается."""

    def handle(self, chunk: PngChunk, result: Inspection, limits: Limits, budget: Budget) -> bool:
        return False


class PngChunks:
    """Обработчики чанков PNG по типу. Чанк без своего обработчика: строчная
    первая буква — вспомогательный (поиск строк), иначе критический (пропуск)."""

    HANDLERS: dict[bytes, ChunkRule] = {
        b'IHDR': HeaderChunk(), b'tEXt': TextChunk(), b'zTXt': CompressedTextChunk(),
        b'iTXt': InternationalTextChunk(), b'iCCP': ColorProfileChunk(), b'eXIf': ExifChunk(), b'IEND': EndChunk()}
    ANCILLARY: ChunkRule = AncillaryChunk()
    CRITICAL: ChunkRule = CriticalChunk()

    @classmethod
    def handler(cls, kind: bytes) -> ChunkRule:
        return cls.HANDLERS.get(kind) or (cls.ANCILLARY if kind[0:1].islower() else cls.CRITICAL)


# Части DOCX.

class PartRule(Protocol):
    """Правило для части DOCX после проверок шифрования, сжатия и лимитов."""

    def matches(self, part: str) -> bool:
        ...

    def handle(self, part: str, content: bytes, result: Inspection, limits: Limits, budget: Budget,
               depth: int) -> None:
        ...


class ActivePart:
    """Макросы, ActiveX, встроенные объекты: блокирующий пропуск. Проверяется
    раньше XML: word/vbaData.xml — активное содержимое, а не текст."""

    def matches(self, part: str) -> bool:
        return ACTIVE_PARTS.search(part) is not None

    def handle(self, part: str, content: bytes, result: Inspection, limits: Limits, budget: Budget,
               depth: int) -> None:
        result.skips.append(Skip('active-content', part, 'макросы, ActiveX или встроенный объект'))


class XmlPart:
    def matches(self, part: str) -> bool:
        return part.lower().endswith(TEXT_PARTS)

    def handle(self, part: str, content: bytes, result: Inspection, limits: Limits, budget: Budget,
               depth: int) -> None:
        result.texts += BlobInspector.xml_texts(content, part)


class NestedPart:
    """Любая другая часть — вложенный файл; подходит всегда, поэтому последняя."""

    def matches(self, part: str) -> bool:
        return True

    def handle(self, part: str, content: bytes, result: Inspection, limits: Limits, budget: Budget,
               depth: int) -> None:
        result.merge(BlobInspector.inspect_blob(content, limits, budget, depth + 1), part)


class DocxParts:
    """Правила частей DOCX; применяется первое подходящее по порядку ORDER."""

    ORDER: tuple[PartRule, ...] = (ActivePart(), XmlPart(), NestedPart())

    @classmethod
    def handler(cls, part: str) -> PartRule:
        return next(rule for rule in cls.ORDER if rule.matches(part))


class InspectorServer:
    """Рабочий процесс разбора: протокол --serve, лимит процессора на версию, режим --inspect."""

    @staticmethod
    def read_exact(stream: io.BufferedReader, size: int) -> bytes | None:
        data = stream.read(size)
        return data if len(data) == size else None

    @staticmethod
    def limit_cpu(cpu_per_file: int) -> None:
        """Мягкий лимит процессорного времени: уже израсходованное плюс одна версия.
        Превышение — SIGXCPU, процесс завершается, хост блокирует эту версию."""
        usage = resource.getrusage(resource.RUSAGE_SELF)
        _, hard = resource.getrlimit(resource.RLIMIT_CPU)
        soft = int(usage.ru_utime + usage.ru_stime) + cpu_per_file
        resource.setrlimit(resource.RLIMIT_CPU, (soft if hard == resource.RLIM_INFINITY else min(soft, hard), hard))

    @staticmethod
    def serve(max_request: int, cpu_per_file: int) -> None:
        """Версии по очереди до закрытия stdin. Нарушение протокола — выход с ошибкой."""
        source, target = sys.stdin.buffer, sys.stdout.buffer
        while True:
            header = source.read(FRAME.size)
            if not header:
                return
            if len(header) != FRAME.size:
                raise SystemExit(3)
            size, sequence = FRAME.unpack(header)
            if size > max_request:
                raise SystemExit(3)
            data = InspectorServer.read_exact(source, size)
            if data is None:
                raise SystemExit(3)
            InspectorServer.limit_cpu(cpu_per_file)
            report = {**BlobInspector.inspect_blob(data).to_json(), 'sequence': sequence}
            body = json.dumps(report, ensure_ascii=False).encode()
            target.write(RESPONSE.pack(len(body)) + body)
            target.flush()

    @staticmethod
    def main() -> None:
        arguments = sys.argv[1:]
        if arguments == ['--inspect']:
            json.dump(BlobInspector.inspect_blob(sys.stdin.buffer.read()).to_json(), sys.stdout, ensure_ascii=False)
        elif len(arguments) == 5 and arguments[0] == '--serve' and arguments[1] == '--max-request' \
                and arguments[3] == '--cpu-per-file':
            InspectorServer.serve(int(arguments[2]), int(arguments[4]))
        else:
            raise SystemExit('usage: audit_inspect.py --inspect < blob | --serve --max-request N --cpu-per-file S')


# Прежние имена модуля: совместимость импортов (тесты, стенды, внешние вызовы).
string_runs = BlobInspector.string_runs
detect = BlobInspector.detect
inspect_png = BlobInspector.inspect_png
exif_has_gps = BlobInspector.exif_has_gps
inspect_ico = BlobInspector.inspect_ico
inspect_font = BlobInspector.inspect_font
font_names = BlobInspector.font_names
inspect_docx = BlobInspector.inspect_docx
xml_texts = BlobInspector.xml_texts
inspect_blob = BlobInspector.inspect_blob
extract_part = BlobInspector.extract_part
read_exact = InspectorServer.read_exact
limit_cpu = InspectorServer.limit_cpu
serve = InspectorServer.serve
main = InspectorServer.main


if __name__ == '__main__':
    InspectorServer.main()
