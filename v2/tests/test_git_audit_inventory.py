"""Аудит публикации: Sphinx objects.inv со сжатой частью (синтетика).

Регрессия: сжатая часть без байта 0 проверялась как «текст» без распаковки,
и маркер внутри неё проходил аудит. Теперь инвентарь распаковывается с
лимитами и проверяется построчно. Повреждённый или слишком большой файл —
явный пропуск с причиной, пропуск блокирует публикацию.
"""

import json
import os
import random
import subprocess
import sys
import tempfile
import unittest
import zlib
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
DOMAIN = 'corp-synth.test'
MARKED = f'ref std:label -1 https://git.{DOMAIN}/docs/x.html Внутренняя'
SETTINGS = {'provider': 'github', 'origin': 'https://github.com', 'repository': 'synth-owner/app'}
HEADER = ('# Sphinx inventory version 2\n# Project: {project}\n# Version: 1.0\n'
          '# The remainder of this file is compressed using zlib.\n')


def inventory(entries: list[str], project: str = 'App', without_nul: bool | None = None,
              header: bytes | None = None) -> bytes:
    """without_nul=True — сжатая часть без байта 0 (такую прежний аудит считал
    текстом), False — с байтом 0, None — как получится. header заменяет
    заголовок: так строятся повреждённые и неизвестные версии."""
    header = HEADER.format(project=project).encode() if header is None else header
    for salt in range(10000):
        # Достаточно записей, чтобы zlib выбрал динамический код Хаффмана:
        # конец фиксированного блока почти всегда даёт байт 0.
        lines = entries + [f'api.func{index} py:function 1 api.html#$ -' for index in range(60)] + \
            [f'pad{salt} std:label -1 pad.html#p{salt} -']
        body = zlib.compress(('\n'.join(lines) + '\n').encode(), 9)
        if without_nul is None or (b'\0' in body) != without_nul:
            return header + body
    raise RuntimeError('не удалось подобрать сжатую часть')


class InventoryStand(unittest.TestCase):
    """Кандидат публикации во временном каталоге и вызов CLI аудита."""

    def setUp(self) -> None:
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.env = {**os.environ, 'GIT_CONFIG_GLOBAL': os.devnull, 'GIT_CONFIG_NOSYSTEM': '1',
                    'GIT_AUTHOR_NAME': 'F', 'GIT_AUTHOR_EMAIL': 'f@example.invalid',
                    'GIT_COMMITTER_NAME': 'F', 'GIT_COMMITTER_EMAIL': 'f@example.invalid'}
        (self.root / 'repository.json').write_text(json.dumps(SETTINGS))
        (self.root / 'audit-rules.json').write_text(json.dumps({'domains': [DOMAIN]}))
        (self.root / 'public').mkdir()
        self.count = 0

    def audit(self, files: dict[str, bytes]) -> tuple[int, dict[str, object]]:
        """Кандидат с одним коммитом через CLI публикации (--candidate)."""
        self.count += 1
        seed = self.root / f'seed-{self.count}'
        clean = self.root / f'view-{self.count:0>10}' / 'clean.git'
        subprocess.run(['git', 'init', '-q', '-b', 'main', str(seed)], env=self.env, check=True)
        for name, content in files.items():
            (seed / name).parent.mkdir(parents=True, exist_ok=True)
            (seed / name).write_bytes(content)
        subprocess.run(['git', '-C', str(seed), 'add', '-A'], env=self.env, check=True)
        subprocess.run(['git', '-C', str(seed), 'commit', '-qm', 'снимок'], env=self.env, check=True)
        subprocess.run(['git', 'clone', '-q', '--bare', str(seed), str(clean)], env=self.env, check=True)
        report = self.root / f'report-{self.count}.json'
        result = subprocess.run(
            [sys.executable, str(ROOT / 'v2/host/git_audit.py'), str(self.root / 'public'),
             str(self.root / 'repository.json'), str(self.root / 'audit-rules.json'), str(report),
             '--candidate', str(clean)], env=self.env, capture_output=True, text=True, timeout=300)
        self.assertNotIn(DOMAIN, result.stdout + result.stderr, 'значения находок не выводятся')
        return result.returncode, json.loads(report.read_text())


class SphinxInventoryAuditTest(InventoryStand):
    def test_marker_in_compressed_part_blocks_publication(self) -> None:
        for without_nul in (True, False):
            with self.subTest(without_nul=without_nul):
                data = inventory([MARKED], without_nul=without_nul)
                self.assertEqual(b'\0' in data, not without_nul)
                code, report = self.audit({'docs/_build/objects.inv': data})
                self.assertEqual(code, 2, 'публикация остановлена')
                self.assertEqual({(item['path'], item['rule']) for item in report['findings']},
                                 {('docs/_build/objects.inv', 'domain')})
                self.assertEqual(report['skipped'], [])

    def test_marker_in_header_blocks_publication(self) -> None:
        code, report = self.audit({'objects.inv': inventory(['a std:label -1 a.html A'], project=f'docs.{DOMAIN}')})
        self.assertEqual(code, 2)
        self.assertEqual([item['line'] for item in report['findings']], [2])

    def test_clean_inventory_passes(self) -> None:
        for without_nul in (True, False):
            with self.subTest(without_nul=without_nul):
                code, report = self.audit({'objects.inv': inventory(['a std:label -1 a.html A'],
                                                                    without_nul=without_nul)})
                self.assertEqual(code, 0)
                self.assertEqual((report['findings'], report['skipped']), ([], []))

    def test_corrupted_inventory_is_skipped_and_blocks(self) -> None:
        good = inventory([MARKED])
        header_end = good.index(b'zlib.\n') + len(b'zlib.\n')
        cases = {
            'обрезанный поток': good[:-12],
            'мусор вместо потока': good[:header_end] + bytes(range(1, 200)),
            'данные после потока': good + '\nлишнее'.encode(),
        }
        for name, data in cases.items():
            with self.subTest(name):
                code, report = self.audit({'objects.inv': data})
                self.assertEqual(code, 2)
                self.assertEqual([(item['path'], item['reason']) for item in report['skipped']],
                                 [('objects.inv', 'inventory-corrupt')])

    def test_oversized_inventory_is_skipped_and_blocks(self) -> None:
        bomb = HEADER.format(project='App').encode() + zlib.compress(b'a std:label -1 a.html A\n' * 800000, 9)
        self.assertLess(len(bomb), 2 * 1024 * 1024)
        random.seed(7)
        lines = [f'n{random.getrandbits(128):032x} std:label -1 p{random.getrandbits(64):x}.html -'
                 for _ in range(70000)]
        huge = HEADER.format(project='App').encode() + zlib.compress(('\n'.join(lines) + '\n').encode(), 1)
        self.assertGreater(len(huge), 2 * 1024 * 1024)
        for name, data, reason in (('распаковка больше лимита', bomb, 'inventory-too-large'),
                                   ('файл больше 2 МБ', huge, 'too-large')):
            with self.subTest(name):
                code, report = self.audit({'objects.inv': data})
                self.assertEqual(code, 2)
                self.assertEqual([item['reason'] for item in report['skipped']], [reason])

    def test_other_binaries_are_still_skipped(self) -> None:
        code, report = self.audit({'tool.bin': b'\0\1\2 unknown binary', 'README.md': b'# App\n'})
        self.assertEqual(code, 2)
        self.assertEqual([(item['path'], item['reason']) for item in report['skipped']], [('tool.bin', 'binary')])


V2 = b'# Sphinx inventory version 2\n'
PROJECT = b'# Project: App\n'
VERSION = b'# Version: 1.0\n'
ZLIB = b'# The remainder of this file is compressed using zlib.\n'
V1_ENTRIES = b'index std:doc index.html\napi.func mod:func api.html#func\n'


class SphinxInventoryHeaderTest(InventoryStand):
    """Строгий заголовок. Регрессия проверки 0010 на хосте: неполный заголовок
    v2 или четвёртая строка без zlib отправляли сжатую часть в текстовую
    проверку, и маркер в ней проходил аудит."""

    def assert_skipped(self, data: bytes, reason: str) -> None:
        self.assertNotIn(b'\0', data, 'без байта 0: прежний разбор считал бы это текстом')
        code, report = self.audit({'objects.inv': data})
        self.assertEqual(code, 2, 'публикация остановлена')
        self.assertEqual([(item['path'], item['reason']) for item in report['skipped']], [('objects.inv', reason)])

    def test_damaged_v2_header_blocks(self) -> None:
        cases = {
            'нет строки zlib': V2 + PROJECT + VERSION,
            'нет строк Version и zlib': V2 + PROJECT,
            'только строка версии': V2,
            'четвёртая строка без zlib': V2 + PROJECT + VERSION + b'# The remainder of this file is compressed.\n',
            'zlib не в четвёртой строке': V2 + PROJECT + ZLIB + VERSION,
            'нет строки Project': V2 + b'# Name: App\n' + VERSION + ZLIB,
            'нет строки Version': V2 + PROJECT + b'# Release: 1.0\n' + ZLIB,
            'CRLF в заголовке': V2.replace(b'\n', b'\r\n') + PROJECT + VERSION + ZLIB,
            'управляющий символ в заголовке': V2 + b'# Project: A\x1bpp\n' + VERSION + ZLIB,
        }
        for name, header in cases.items():
            with self.subTest(name):
                self.assert_skipped(inventory([MARKED], header=header, without_nul=True), 'inventory-corrupt')
        with self.subTest('обрыв посреди заголовка'):
            self.assert_skipped(V2 + b'# Project: Ap', 'inventory-corrupt')

    def test_valid_v1_is_read_as_text(self) -> None:
        clean = b'# Sphinx inventory version 1\n' + PROJECT + VERSION + V1_ENTRIES
        code, report = self.audit({'objects.inv': clean})
        self.assertEqual(code, 0)
        self.assertEqual((report['findings'], report['skipped']), ([], []))
        marked = clean + f'ext.ref mod:data https://git.{DOMAIN}/x.html\n'.encode()
        code, report = self.audit({'objects.inv': marked})
        self.assertEqual(code, 2)
        self.assertEqual([(item['line'], item['rule']) for item in report['findings']], [(6, 'domain')])
        self.assertEqual(report['skipped'], [])

    def test_damaged_v1_blocks(self) -> None:
        v1 = b'# Sphinx inventory version 1\n'
        self.assert_skipped(inventory([MARKED], header=v1 + PROJECT + VERSION, without_nul=True), 'inventory-corrupt')
        self.assert_skipped(v1 + PROJECT + b'# Release: 1\n' + V1_ENTRIES, 'inventory-corrupt')
        self.assert_skipped(v1 + PROJECT + VERSION + b'name std:doc \x01\x02\x03 x\n', 'inventory-corrupt')

    def test_unknown_versions_block(self) -> None:
        for first in (b'# Sphinx inventory version 3\n', b'# Sphinx inventory version 2.1\n',
                      b'# Sphinx inventory version 02\n', b'# Sphinx inventory version\n',
                      b'# Sphinx inventory version 2 \n', b'# Sphinx inventory version two\n'):
            with self.subTest(first=first):
                self.assert_skipped(inventory([MARKED], header=first + PROJECT + VERSION + ZLIB, without_nul=True),
                                    'inventory-unsupported')

    def test_binary_payload_inside_v2_blocks(self) -> None:
        payload = zlib.compress(b'\x89PNG\r\n\x1a\n' + bytes(range(256)) * 4, 9)
        code, report = self.audit({'objects.inv': V2 + PROJECT + VERSION + ZLIB + payload})
        self.assertEqual(code, 2)
        self.assertEqual([item['reason'] for item in report['skipped']], ['inventory-corrupt'])


if __name__ == '__main__':
    unittest.main()
