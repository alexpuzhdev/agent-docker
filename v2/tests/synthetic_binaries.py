"""Синтетические бинарные файлы для проверки аудита публикации.

Только стандартная библиотека. Каждый генератор строит минимальный корректный
файл формата и кладёт переданную строку туда, где в реальных файлах бывают
метаданные или текст: таблица name шрифта, текстовые чанки и EXIF PNG, части
DOCX, атомы MP4, сжатая часть Sphinx objects.inv.
"""

import io
import struct
import zipfile
import zlib


# PNG и ICO.

def png_chunk(kind: bytes, data: bytes) -> bytes:
    return struct.pack('>I', len(data)) + kind + data + struct.pack('>I', zlib.crc32(kind + data) & 0xFFFFFFFF)


def exif(text: str = '', gps: bool = False) -> bytes:
    """TIFF с IFD0: ImageDescription (0x010E) и, по желанию, указатель GPS IFD (0x8825)."""
    value = text.encode() + b'\0'
    entries = [(0x010E, 2, len(value))]
    if gps:
        entries.append((0x8825, 4, 1))
    header = b'MM\x00\x2a' + struct.pack('>I', 8)
    ifd_size = 2 + 12 * len(entries) + 4
    value_offset = 8 + ifd_size
    gps_offset = value_offset + len(value)
    ifd = struct.pack('>H', len(entries))
    for tag, kind, count in entries:
        if tag == 0x010E:
            ifd += struct.pack('>HHII', tag, kind, count, value_offset)
        else:
            ifd += struct.pack('>HHII', tag, kind, count, gps_offset)
    ifd += struct.pack('>I', 0)
    gps_ifd = struct.pack('>H', 1) + struct.pack('>HHI4s', 0x0001, 2, 2, b'N\0\0\0') + struct.pack('>I', 0)
    return header + ifd + value + (gps_ifd if gps else b'')


def png(width: int = 1, height: int = 1, text: dict[str, str] | None = None, ztext: dict[str, str] | None = None,
        itext: dict[str, str] | None = None, exif_text: str | None = None, gps: bool = False,
        icc_name: str | None = None, icc_text: str = '', trailing: bytes = b'') -> bytes:
    data = b'\x89PNG\r\n\x1a\n'
    data += png_chunk(b'IHDR', struct.pack('>IIBBBBB', width, height, 8, 2, 0, 0, 0))
    if icc_name is not None:
        profile = b'\0' * 128 + b'desc' + icc_text.encode('utf-16-be')
        data += png_chunk(b'iCCP', icc_name.encode('latin-1') + b'\0\0' + zlib.compress(profile))
    for key, value in (text or {}).items():
        data += png_chunk(b'tEXt', key.encode('latin-1') + b'\0' + value.encode('latin-1'))
    for key, value in (ztext or {}).items():
        data += png_chunk(b'zTXt', key.encode('latin-1') + b'\0\0' + zlib.compress(value.encode('latin-1')))
    for key, value in (itext or {}).items():
        data += png_chunk(b'iTXt', key.encode('latin-1') + b'\0\x01\0' + b'\0' + b'\0' +
                          zlib.compress(value.encode()))
    if exif_text is not None or gps:
        data += png_chunk(b'eXIf', exif(exif_text or '', gps))
    rows = b''.join(b'\0' + b'\0' * (3 * width) for _ in range(height))
    data += png_chunk(b'IDAT', zlib.compress(rows))
    data += png_chunk(b'IEND', b'')
    return data + trailing


def ico(entries: list[bytes]) -> bytes:
    """ICO с картинками PNG или BMP (DIB с BITMAPINFOHEADER)."""
    header = struct.pack('<HHH', 0, 1, len(entries))
    offset = 6 + 16 * len(entries)
    directory = b''
    for image in entries:
        directory += struct.pack('<BBBBHHII', 16, 16, 0, 0, 1, 32, len(image), offset)
        offset += len(image)
    return header + directory + b''.join(entries)


def bmp_dib(width: int = 16, height: int = 16) -> bytes:
    info = struct.pack('<IiiHHIIiiII', 40, width, height * 2, 1, 32, 0, 0, 0, 0, 0, 0)
    return info + b'\0' * (width * height * 4) + b'\0' * (((width + 31) // 32) * 4 * height)


# Шрифты.

def sfnt(names: dict[int, str], extra_tables: dict[bytes, bytes] | None = None, flavor: bytes = b'\x00\x01\x00\x00') -> bytes:
    """Минимальный TTF/OTF: таблица name (платформа 3, UTF-16BE) и дополнительные таблицы."""
    records = b''
    strings = b''
    for name_id, value in sorted(names.items()):
        encoded = value.encode('utf-16-be')
        records += struct.pack('>HHHHHH', 3, 1, 0x409, name_id, len(encoded), len(strings))
        strings += encoded
    name = struct.pack('>HHH', 0, len(names), 6 + 12 * len(names)) + records + strings
    tables = {b'name': name, **(extra_tables or {})}
    count = len(tables)
    data_offset = 12 + 16 * count
    directory = b''
    body = b''
    for tag, table in sorted(tables.items()):
        padded = table + b'\0' * (-len(table) % 4)
        directory += struct.pack('>4sIII', tag, 0, data_offset + len(body), len(table))
        body += padded
    return flavor + struct.pack('>HHHH', count, 16, 0, 0) + directory + body


# DOCX.

CONTENT_TYPES = ('<?xml version="1.0" encoding="UTF-8"?><Types xmlns="http://schemas.openxmlformats.org/package/2006/'
                 'content-types"><Default Extension="xml" ContentType="application/xml"/></Types>')
W = 'http://schemas.openxmlformats.org/wordprocessingml/2006/main'


def docx(body: list[list[str]], creator: str = 'Автор', company: str = '', link: str = '',
         comment_author: str = '', media: dict[str, bytes] | None = None, extra: dict[str, bytes] | None = None,
         doctype: bool = False) -> bytes:
    """body — абзацы из прогонов: текст одного абзаца может быть разбит на несколько w:t."""
    paragraphs = ''.join('<w:p>' + ''.join(f'<w:r><w:t>{run}</w:t></w:r>' for run in runs) + '</w:p>' for runs in body)
    prolog = '<?xml version="1.0" encoding="UTF-8"?>'
    if doctype:
        prolog += '<!DOCTYPE lolz [<!ENTITY lol "lol"><!ENTITY lol2 "&lol;&lol;&lol;&lol;">]>'
    document = f'{prolog}<w:document xmlns:w="{W}"><w:body>{paragraphs}</w:body></w:document>'
    core = ('<?xml version="1.0" encoding="UTF-8"?><cp:coreProperties xmlns:cp="http://schemas.openxmlformats.org/'
            'package/2006/metadata/core-properties" xmlns:dc="http://purl.org/dc/elements/1.1/">'
            f'<dc:creator>{creator}</dc:creator><cp:lastModifiedBy>{creator}</cp:lastModifiedBy></cp:coreProperties>')
    app = ('<?xml version="1.0" encoding="UTF-8"?><Properties xmlns="http://schemas.openxmlformats.org/officeDocument/'
           f'2006/extended-properties"><Company>{company}</Company></Properties>')
    rels = ('<?xml version="1.0" encoding="UTF-8"?><Relationships xmlns="http://schemas.openxmlformats.org/package/'
            '2006/relationships">' + (f'<Relationship Id="rId9" Type="hyperlink" Target="{link}" TargetMode="External"/>'
                                      if link else '') + '</Relationships>')
    output = io.BytesIO()
    with zipfile.ZipFile(output, 'w', zipfile.ZIP_DEFLATED) as archive:
        archive.writestr('[Content_Types].xml', CONTENT_TYPES)
        archive.writestr('word/document.xml', document)
        archive.writestr('docProps/core.xml', core)
        archive.writestr('docProps/app.xml', app)
        archive.writestr('word/_rels/document.xml.rels', rels)
        if comment_author:
            archive.writestr('word/comments.xml', f'<?xml version="1.0"?><w:comments xmlns:w="{W}"><w:comment '
                                                  f'w:author="{comment_author}"><w:p><w:r><w:t>ок</w:t></w:r></w:p>'
                                                  '</w:comment></w:comments>')
        for name, content in (media or {}).items():
            archive.writestr(f'word/media/{name}', content)
        for name, content in (extra or {}).items():
            archive.writestr(name, content)
    return output.getvalue()


def encrypted_flag(archive: bytes) -> bytes:
    """Ставит флаг шифрования у первой записи (локальный и центральный заголовки)."""
    data = bytearray(archive)
    data[6] |= 1
    central = data.find(b'PK\x01\x02')
    data[central + 8] |= 1
    return bytes(data)


def zip_bomb(size: int = 64 * 1024 * 1024) -> bytes:
    output = io.BytesIO()
    with zipfile.ZipFile(output, 'w', zipfile.ZIP_DEFLATED) as archive:
        archive.writestr('[Content_Types].xml', CONTENT_TYPES)
        archive.writestr('word/document.xml', b'\0' * size)
    return output.getvalue()


# MP4.

def box(kind: bytes, payload: bytes) -> bytes:
    return struct.pack('>I', 8 + len(payload)) + kind + payload


XMP_UUID = bytes.fromhex('be7acfcb97a942e89c71999491e3afac')


def mp4(title: str = '', comment: str = '', xmp: str = '', subtitle: str = '', mdat_size: int = 64,
        audio: bool = False, truncate: int = 0) -> bytes:
    ftyp = box(b'ftyp', b'isom' + struct.pack('>I', 512) + b'isomiso2mp41')
    items = b''
    for kind, value in ((b'\xa9nam', title), (b'\xa9cmt', comment)):
        if value:
            items += box(kind, box(b'data', struct.pack('>II', 1, 0) + value.encode()))
    meta = box(b'meta', b'\0\0\0\0' + box(b'hdlr', b'\0' * 8 + b'mdirappl' + b'\0' * 9) + box(b'ilst', items))
    handlers = box(b'trak', box(b'mdia', box(b'hdlr', b'\0' * 8 + b'vide' + b'\0' * 13)))
    if subtitle:
        handlers += box(b'trak', box(b'mdia', box(b'hdlr', b'\0' * 8 + b'text' + b'\0' * 13) +
                                     box(b'minf', box(b'stbl', box(b'stsd', b'\0' * 8 + box(b'tx3g', b'\0' * 30))))))
    if audio:
        handlers += box(b'trak', box(b'mdia', box(b'hdlr', b'\0' * 8 + b'soun' + b'\0' * 13)))
    moov = box(b'moov', box(b'mvhd', b'\0' * 100) + handlers + box(b'udta', meta))
    sample = struct.pack('>H', len(subtitle.encode())) + subtitle.encode() if subtitle else b''
    data = ftyp + moov + (box(b'uuid', XMP_UUID + xmp.encode()) if xmp else b'') + \
        box(b'mdat', sample + b'\x11' * max(0, mdat_size - len(sample)))
    return data[:len(data) - truncate] if truncate else data


# Sphinx objects.inv.

def objects_inv(project: str, entries: list[str], without_nul: bool = False) -> bytes:
    """Инвентарь Sphinx v2. without_nul подбирает содержимое так, чтобы в сжатой
    части не было байта 0: такой файл текущий аудит считает текстом."""
    header = (f'# Sphinx inventory version 2\n# Project: {project}\n# Version: 1.0\n'
              '# The remainder of this file is compressed using zlib.\n').encode()
    for salt in range(10000):
        # Короткий поток zlib сжимает фиксированным кодом Хаффмана, конец блока
        # которого (семь нулевых битов) почти всегда даёт байт 0; набор
        # обычных записей включает динамический код.
        padding = [f'api.func{index} py:function 1 api.html#$ -' for index in range(60)] if without_nul else []
        lines = entries + padding + ([f'pad{salt} std:label -1 pad.html#p{salt} -'] if without_nul else [])
        body = zlib.compress(('\n'.join(lines) + '\n').encode(), 9)
        if not without_nul or b'\0' not in body:
            return header + body
    raise RuntimeError('не удалось подобрать сжатую часть без байта 0')
