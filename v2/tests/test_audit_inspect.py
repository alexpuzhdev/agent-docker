"""Хостовый аудит нетекстовых файлов: TTF/OTF/TTC, PNG, ICO, DOCX (синтетика).

Маркер в метаданных, тексте частей, сжатых потоках и вложениях блокирует
публикацию; чистые TTF и DOCX без картинок проходят; пиксели, вложения,
неподдерживаемые, повреждённые и зашифрованные файлы и превышение лимитов
блокируют с причиной и идентификатором версии. Обхода блокировки нет.
Сеть, токены и реальные файлы не используются.
"""

import json
import os
import signal
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path[:0] = [str(ROOT / 'v2/host'), str(Path(__file__).resolve().parent)]
import audit_inspect as inspect  # noqa: E402
import git_audit  # noqa: E402
import synthetic_binaries as synth  # noqa: E402
from git_audit import AuditRules, GitAuditRepository, MirrorAudit  # noqa: E402

DOMAIN = 'corp-synth.test'
URL = f'https://git.{DOMAIN}/team/app'
PERSON = 'Ivan Synth'
COMPANY = 'Synth Corp'
SAVED = {'domains': [DOMAIN], 'markers': [PERSON, COMPANY]}
SETTINGS = {'provider': 'github', 'origin': 'https://github.com', 'repository': 'synth-owner/app'}
RULES = AuditRules.load(SAVED, SETTINGS).strict()


def verdict(data: bytes) -> tuple[set[str], set[str]]:
    """Правила аудита (блокирующие) и коды пропуска для одной версии файла."""
    result = inspect.inspect_blob(data)
    rules = {rule for text in result.texts for line in text.text.splitlines() for rule in RULES.matches(line)}
    rules |= {rule for _, rule in result.extra_rules}
    return set(AuditRules.blocking(sorted(rules))), {skip.code for skip in result.skips}


class FormatMatrixTest(unittest.TestCase):
    MARKED = {
        'ttf name: копирайт': (lambda: synth.sfnt({0: f'© {PERSON}', 1: 'App Sans'}), {'marker'}, set()),
        'ttf name: URL производителя': (lambda: synth.sfnt({1: 'App Sans', 11: URL}), {'domain'}, set()),
        'ttf таблица meta': (lambda: synth.sfnt({1: 'App'}, {b'meta': b'\0' * 16 + URL.encode()}), {'domain'}, set()),
        'otf name': (lambda: synth.sfnt({0: PERSON}, flavor=b'OTTO'), {'marker'}, set()),
        'png tEXt': (lambda: synth.png(text={'Author': PERSON}), {'marker'}, {'visual-review'}),
        'png zTXt (сжатый)': (lambda: synth.png(ztext={'Comment': URL}), {'domain'}, {'visual-review'}),
        'png iTXt XMP (сжатый)': (lambda: synth.png(itext={'XML:com.adobe.xmp': f'<x>{URL}</x>'}),
                                  {'domain'}, {'visual-review'}),
        'png eXIf описание': (lambda: synth.png(exif_text=f'shot of {URL}'), {'domain'}, {'visual-review'}),
        'png eXIf GPS': (lambda: synth.png(exif_text='shot', gps=True), {'image-location'}, {'visual-review'}),
        'png iCCP профиль': (lambda: synth.png(icc_name='p', icc_text=DOMAIN), {'domain'}, {'visual-review'}),
        'ico с PNG внутри': (lambda: synth.ico([synth.png(16, 16, text={'Author': PERSON}), synth.bmp_dib()]),
                             {'marker'}, {'visual-review'}),
        'docx текст из нескольких прогонов': (lambda: synth.docx([['git.corp-', 'synth', '.test/x']]), {'domain'}, set()),
        'docx core.xml автор': (lambda: synth.docx([['x']], creator=PERSON), {'marker'}, set()),
        'docx app.xml компания': (lambda: synth.docx([['x']], company=COMPANY), {'marker'}, set()),
        'docx ссылка в rels': (lambda: synth.docx([['x']], link=URL), {'domain'}, set()),
        'docx автор комментария': (lambda: synth.docx([['x']], comment_author=PERSON), {'marker'}, set()),
        'docx картинка-вложение': (lambda: synth.docx([['x']], media={'image1.png': synth.png(text={'Software': URL})}),
                                   {'domain'}, {'visual-review'}),
    }

    CLEAN = {
        'ttf': (lambda: synth.sfnt({1: 'App Sans', 4: 'App Sans Regular'}), set()),
        'png': (lambda: synth.png(16, 16), {'visual-review'}),
        'ico': (lambda: synth.ico([synth.png(16, 16), synth.bmp_dib()]), {'visual-review'}),
        'docx': (lambda: synth.docx([['Руководство']]), set()),
        'docx с картинкой': (lambda: synth.docx([['x']], media={'image1.png': synth.png()}), {'visual-review'}),
    }

    FAIL_CLOSED = {
        'WOFF2': (b'wOF2' + b'\0' * 40, 'unsupported'),
        'MP4 (вне этого этапа)': (synth.mp4(), 'unsupported'),
        'ZIP не DOCX': (synth.docx([['x']], extra={}).replace(b'word/document.xml', b'word/documenX.xml'), 'unsupported'),
        'PNG + архив после IEND': (synth.png(trailing=synth.docx([['x']])), 'trailing-data'),
        'обрезанный PNG': (synth.png()[:-6], 'parse-error'),
        'неверная CRC PNG': (synth.png()[:-1] + b'\0', 'parse-error'),
        'ICO за пределами файла': (synth.ico([synth.png()])[:-20], 'parse-error'),
        'обрезанный TTF': (synth.sfnt({1: 'App'})[:20], 'parse-error'),
        'DOCX: шифрование': (synth.encrypted_flag(synth.docx([['x']])), 'encrypted'),
        'DOCX: DOCTYPE': (synth.docx([['x']], doctype=True), 'parse-error'),
        'DOCX: макросы': (synth.docx([['x']], extra={'word/vbaProject.bin': b'\0\1'}), 'active-content'),
        'DOCX: встроенный объект': (synth.docx([['x']], extra={'word/embeddings/oleObject1.bin': b'\0\1'}),
                                    'active-content'),
        'DOCX: вложение EMF': (synth.docx([['x']], media={'image1.emf': b'\x01\0\0\0emf'}), 'unsupported'),
        'DOCX: zip-бомба': (synth.zip_bomb(), 'limit-exceeded'),
    }

    def test_marker_blocks_each_class(self) -> None:
        for name, (build, rules, skips) in self.MARKED.items():
            with self.subTest(name):
                self.assertEqual(verdict(build()), (rules, skips))

    def test_clean_files(self) -> None:
        for name, (build, skips) in self.CLEAN.items():
            with self.subTest(name):
                self.assertEqual(verdict(build()), (set(), skips))

    def test_active_part_has_priority_over_xml(self) -> None:
        """word/vbaData.xml подходит и под активное содержимое, и под XML-часть:
        побеждает активное содержимое (блокирующий пропуск), а не разбор XML."""
        data = synth.docx([['x']], extra={'word/vbaData.xml': f'<?xml version="1.0"?><v>{PERSON}</v>'.encode()})
        result = inspect.inspect_blob(data)
        self.assertIn(('active-content', 'word/vbaData.xml'), {(skip.code, skip.part) for skip in result.skips})
        self.assertFalse([text for text in result.texts if text.part.startswith('word/vbaData.xml')],
                         'часть не разбиралась как XML')
        self.assertEqual(verdict(data)[1], {'active-content'})

    def test_rule_order(self) -> None:
        self.assertEqual([rule.kind for rule in inspect.FormatSignatures.ORDER], ['png', 'ico', 'font', 'zip'])
        self.assertEqual([type(rule).__name__ for rule in inspect.DocxParts.ORDER], ['ActivePart', 'XmlPart', 'NestedPart'])
        self.assertIsInstance(inspect.PngChunks.handler(b'IDAT'), inspect.CriticalChunk)
        self.assertIsInstance(inspect.PngChunks.handler(b'zzzz'), inspect.AncillaryChunk)

    def test_fail_closed(self) -> None:
        for name, (data, code) in self.FAIL_CLOSED.items():
            with self.subTest(name):
                self.assertIn(code, verdict(data)[1])

    def test_isolated_run_and_failures(self) -> None:
        data = synth.docx([['x']], creator=PERSON)
        report = git_audit.inspect_isolated(data)
        self.assertEqual(report['kind'], 'docx')
        self.assertTrue(any(PERSON in item['text'] for item in report['texts']))
        for name, arguments in (('тайм-аут', {'timeout': 0.001}), ('нехватка памяти', {'memory': 8 * 1024 * 1024})):
            with self.subTest(name):
                failed = git_audit.inspect_isolated(data, **arguments)
                self.assertEqual([item['code'] for item in failed['skips']], ['inspect-failed'])


class PublicationGateTest(unittest.TestCase):
    """Через CLI публикации (git_audit.py --candidate), как при синхронизации."""

    def setUp(self) -> None:
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.env = {**os.environ, 'GIT_CONFIG_GLOBAL': os.devnull, 'GIT_CONFIG_NOSYSTEM': '1',
                    'GIT_AUTHOR_NAME': 'F', 'GIT_AUTHOR_EMAIL': 'f@example.invalid',
                    'GIT_COMMITTER_NAME': 'F', 'GIT_COMMITTER_EMAIL': 'f@example.invalid'}
        (self.root / 'repository.json').write_text(json.dumps(SETTINGS))
        (self.root / 'audit-rules.json').write_text(json.dumps(SAVED))
        (self.root / 'public').mkdir()
        self.seed = self.root / 'seed'
        self.git('init', '-q', '-b', 'main', str(self.seed))
        self.count = 0

    def git(self, *arguments: str) -> str:
        return subprocess.run(['git', *arguments], env=self.env, check=True, capture_output=True, text=True).stdout

    def commit(self, files: dict[str, bytes | None]) -> str:
        for name, content in files.items():
            path = self.seed / name
            if content is None:
                path.unlink()
                continue
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(content)
        self.git('-C', str(self.seed), 'add', '-A')
        self.git('-C', str(self.seed), 'commit', '-qm', 'снимок')
        return self.git('-C', str(self.seed), 'rev-parse', 'HEAD').strip()

    def oid(self, path: str, revision: str = 'HEAD') -> str:
        return self.git('-C', str(self.seed), 'rev-parse', f'{revision}:{path}').strip()

    def audit(self) -> tuple[int, dict[str, object], str]:
        self.count += 1
        clean = self.root / f'view-{self.count:0>10}' / 'clean.git'
        self.git('clone', '-q', '--bare', str(self.seed), str(clean))
        before = self.git('-C', str(clean), 'ls-tree', '-r', 'main')
        report = self.root / f'report-{self.count}.json'
        result = subprocess.run(
            [sys.executable, str(ROOT / 'v2/host/git_audit.py'), str(self.root / 'public'),
             str(self.root / 'repository.json'), str(self.root / 'audit-rules.json'), str(report),
             '--candidate', str(clean)], env=self.env, capture_output=True, text=True, timeout=600)
        output = result.stdout + result.stderr
        for value in (DOMAIN, PERSON, COMPANY):
            self.assertNotIn(value, output, 'значения находок не выводятся')
        self.assertEqual(self.git('-C', str(clean), 'ls-tree', '-r', 'main'), before, 'аудит ничего не вырезает')
        return result.returncode, json.loads(report.read_text()), output

    def skips(self, report: dict[str, object]) -> dict[tuple[str, str], dict[str, object]]:
        return {(item['path'], item['reason']): item for item in report['skipped']}  # type: ignore[union-attr]

    def blocking(self, report: dict[str, object]) -> set[tuple[str, str]]:
        return {(item['path'], item['rule']) for item in report['findings']  # type: ignore[union-attr]
                if AuditRules.blocking([item['rule']])}

    def test_clean_font_and_docx_pass(self) -> None:
        self.commit({'fonts/AppSans.ttf': synth.sfnt({1: 'App Sans', 4: 'App Sans Regular'}),
                     'fonts/AppSans.otf': synth.sfnt({1: 'App Sans'}, flavor=b'OTTO'),
                     'docs/manual.docx': synth.docx([['Руководство пользователя']]),
                     'README.md': b'# App\n'})
        code, report, _ = self.audit()
        self.assertEqual(code, 0)
        self.assertEqual((self.blocking(report), report['skipped']), (set(), []))

    def test_markers_block_with_part_and_version(self) -> None:
        self.commit({
            'fonts/Brand.ttf': synth.sfnt({0: f'© {PERSON}', 1: 'Brand'}),
            'assets/banner.png': synth.png(ztext={'Comment': URL}),
            'assets/app.ico': synth.ico([synth.png(16, 16, text={'Author': PERSON})]),
            'docs/core.docx': synth.docx([['x']], creator=PERSON),
            'docs/runs.docx': synth.docx([['git.corp-', 'synth', '.test']]),
            'docs/link.docx': synth.docx([['x']], link=URL),
            'docs/attached.docx': synth.docx([['x']], media={'image1.png': synth.png(text={'Software': URL})}),
        })
        code, report, output = self.audit()
        self.assertEqual(code, 2)
        self.assertIn('Причины пропуска:', output)
        found = {(item['path'], item['part'], item['object']) for item in report['findings']  # type: ignore[union-attr]
                 if AuditRules.blocking([item['rule']])}
        expected = {
            ('fonts/Brand.ttf', 'font0/name:0'), ('assets/banner.png', 'zTXt:Comment'),
            ('assets/app.ico', 'image0/tEXt:Author'), ('docs/core.docx', 'docProps/core.xml'),
            ('docs/runs.docx', 'word/document.xml#text'), ('docs/link.docx', 'word/_rels/document.xml.rels'),
            ('docs/attached.docx', 'word/media/image1.png/tEXt:Software'),
        }
        for path, part in expected:
            with self.subTest(path):
                self.assertIn((path, part, self.oid(path)), found)

    def test_pixels_and_attachments_block_with_reason_and_version(self) -> None:
        self.commit({
            'index.html': b'<link rel="icon" href="assets/app.ico"><img src="assets/logo.png">',
            'assets/logo.png': synth.png(64, 64),
            'assets/app.ico': synth.ico([synth.png(16, 16), synth.bmp_dib()]),
            'docs/guide.docx': synth.docx([['x']], media={'image1.png': synth.png()}),
        })
        code, report, _ = self.audit()
        self.assertEqual(code, 2)
        self.assertEqual(self.blocking(report), set())
        skips = self.skips(report)
        logo = skips[('assets/logo.png', 'visual-review')]
        self.assertEqual((logo['object'], logo['kind'], logo['part'], logo['atTip'], logo['referencedBy']),
                         (self.oid('assets/logo.png'), 'png', 'pixels', True, ['index.html']))
        self.assertIn('не проверяется автоматически', logo['reasonText'])
        icon = skips[('assets/app.ico', 'visual-review')]
        self.assertEqual(icon['referencedBy'], ['index.html'])
        attached = [item for item in report['skipped'] if item['path'] == 'docs/guide.docx']
        self.assertEqual([(item['reason'], item['part'], item['kind']) for item in attached],
                         [('visual-review', 'word/media/image1.png/pixels', 'docx')])

    def test_fail_closed_reasons(self) -> None:
        self.commit({
            'fonts/web.woff2': b'wOF2' + b'\0' * 40,
            'media/demo.mp4': synth.mp4(),
            'shots/broken.png': synth.png()[:-6],
            'shots/polyglot.png': synth.png(trailing=synth.docx([['x']])),
            'docs/secret.docx': synth.encrypted_flag(synth.docx([['x']])),
            'docs/dtd.docx': synth.docx([['x']], doctype=True),
            'docs/macro.docx': synth.docx([['x']], extra={'word/vbaProject.bin': b'\0\1'}),
            'docs/emf.docx': synth.docx([['x']], media={'image1.emf': b'\x01\0\0\0emf'}),
            'docs/bomb.docx': synth.zip_bomb(),
        })
        code, report, _ = self.audit()
        self.assertEqual(code, 2)
        reasons = {(item['path'], item['reason']) for item in report['skipped']}  # type: ignore[union-attr]
        for expected in (('fonts/web.woff2', 'binary'), ('media/demo.mp4', 'binary'),
                         ('shots/broken.png', 'parse-error'), ('shots/polyglot.png', 'trailing-data'),
                         ('docs/secret.docx', 'encrypted'), ('docs/dtd.docx', 'parse-error'),
                         ('docs/macro.docx', 'active-content'), ('docs/emf.docx', 'unsupported'),
                         ('docs/bomb.docx', 'limit-exceeded')):
            with self.subTest(expected):
                self.assertIn(expected, reasons)
        for item in report['skipped']:  # type: ignore[union-attr]
            self.assertTrue(item['object'] and item['reasonText'])

    def test_old_versions_are_audited(self) -> None:
        first = self.commit({'fonts/AppSans.ttf': synth.sfnt({0: f'© {PERSON}', 1: 'App Sans'}),
                             'docs/manual.docx': synth.docx([['x']], company=COMPANY),
                             'docs/screen.png': synth.png(1280, 800)})
        old = {path: self.oid(path) for path in ('fonts/AppSans.ttf', 'docs/manual.docx', 'docs/screen.png')}
        self.commit({'fonts/AppSans.ttf': synth.sfnt({1: 'App Sans'}), 'docs/manual.docx': synth.docx([['x']]),
                     'docs/screen.png': None})
        code, report, _ = self.audit()
        self.assertEqual(code, 2)
        findings = {(item['path'], item['commit'], item['object']) for item in report['findings']  # type: ignore[union-attr]
                    if AuditRules.blocking([item['rule']])}
        self.assertEqual(findings, {('fonts/AppSans.ttf', first, old['fonts/AppSans.ttf']),
                                    ('docs/manual.docx', first, old['docs/manual.docx'])},
                         'нынешние чистые версии не блокируют, старые с маркером — блокируют')
        screen = self.skips(report)[('docs/screen.png', 'visual-review')]
        self.assertEqual((screen['object'], screen['atTip'], screen['referencedBy']), (old['docs/screen.png'], False, []))

    def test_size_limits(self) -> None:
        big_docx = synth.docx([[os.urandom(3000).hex()] for _ in range(1000)])
        self.assertGreater(len(big_docx), git_audit.MAX_BLOB_BYTES)
        self.commit({'docs/big.docx': big_docx})
        code, report, _ = self.audit()
        self.assertEqual((code, report['skipped']), (0, []), 'поддерживаемый формат до 16 МиБ разбирается')
        self.commit({'notes.txt': b'x' * (3 * 1024 * 1024),
                     'docs/huge.bin': b'\x89PNG\r\n\x1a\n' + os.urandom(git_audit.MAX_BINARY_BYTES)})
        code, report, _ = self.audit()
        self.assertEqual(code, 2)
        reasons = {(item['path'], item['reason']) for item in report['skipped']}  # type: ignore[union-attr]
        self.assertIn(('docs/huge.bin', 'too-large'), reasons)
        self.assertIn(('notes.txt', 'too-large'), reasons, 'текст больше 2 МБ, как и раньше, не читается')

    def test_guest_push_range(self) -> None:
        """Push гостя проверяется по диапазону коммитов: картинка блокирует, чистый DOCX — нет."""
        base = self.commit({'README.md': b'# App\n'})
        self.commit({'docs/notes.docx': synth.docx([['заметки']])})
        clean = self.root / 'push.git'
        self.git('clone', '-q', '--bare', str(self.seed), str(clean))
        result = MirrorAudit(GitAuditRepository(clean, self.env, f'{base}..main'), RULES).run()
        self.assertEqual((result['skipped'], AuditRules.blocking([item['rule'] for item in result['findings']])),
                         ([], []))
        self.commit({'docs/shot.png': synth.png()})
        self.git('-C', str(clean), 'fetch', '-q', str(self.seed), '+main:main')
        result = MirrorAudit(GitAuditRepository(clean, self.env, f'{base}..main'), RULES).run()
        self.assertEqual([(item['path'], item['reason']) for item in result['skipped']],
                         [('docs/shot.png', 'visual-review')])

    def test_compressed_inventory_is_audited(self) -> None:
        """Бывший тест прототипа 0009 фиксировал дыру: objects.inv без байта 0 считался
        текстом. После 0010/0011 маркер в сжатой части блокирует публикацию."""
        data = synth.objects_inv('App', [f'ref std:label -1 {URL} Doc'], without_nul=True)
        self.assertNotIn(b'\0', data)
        self.commit({'docs/_build/objects.inv': data})
        code, report, _ = self.audit()
        self.assertEqual(code, 2)
        self.assertEqual(self.blocking(report), {('docs/_build/objects.inv', 'domain')})


FAKE = Path(__file__).resolve().with_name('fake_inspector.py')


def font(extra: bytes = b'', name: str = 'App Sans') -> bytes:
    """Чистый шрифт; extra — байты таблицы meta (маркер отказа подставного процесса)."""
    return synth.sfnt({1: name}, {b'meta': extra} if extra else None)


def alive(pid: int) -> bool:
    try:
        with open(f'/proc/{pid}/stat') as stat:
            return stat.read().rsplit(')', 1)[1].split()[0] != 'Z'
    except (FileNotFoundError, ProcessLookupError):
        # Процесс может исчезнуть между открытием /proc/<pid>/stat и чтением.
        return False


class InspectorPoolTest(unittest.TestCase):
    """Один процесс разбора на запуск аудита: лимиты на каждую версию,
    блокирующий пропуск при сбое, перезапуск и продолжение, завершение при отмене."""

    def pool(self, timeout: float = 3, cpu: int = 30, **keywords: object) -> git_audit.InspectorPool:
        pool = git_audit.InspectorPool(command=[sys.executable, '-B', str(FAKE), str(ROOT / 'v2/host'), str(cpu)],
                                       timeout=timeout, **keywords)
        self.addCleanup(pool.close)
        return pool

    def codes(self, report: dict) -> list[tuple[str, str]]:
        return [(item['code'], item['detail']) for item in report['skips']]

    def test_one_process_for_many_versions(self) -> None:
        pool = git_audit.InspectorPool()
        self.addCleanup(pool.close)
        for number in range(40):
            report = pool.inspect(font(name=f'App {number}'))
            self.assertEqual((report['kind'], report['skips']), ('font', []))
        self.assertEqual(pool.starts, 1)

    def test_failures_block_only_current_version_and_restart(self) -> None:
        cases = {
            'FAULT:HANG': 'время разбора истекло',
            'FAULT:CRASH': 'процесс разбора завершился (код 9)',
            'FAULT:GARBAGE': 'некорректный ответ процесса разбора',
            'FAULT:HUGE': 'ответ больше лимита',
            'FAULT:EXTRA': 'лишние данные в ответе процесса разбора',
            'FAULT:SEQUENCE': 'некорректный ответ процесса разбора',
        }
        pool = self.pool()
        for fault, detail in cases.items():
            with self.subTest(fault):
                self.assertEqual(pool.inspect(font())['skips'], [], 'до сбоя')
                worker = pool.process.pid  # type: ignore[union-attr]
                started = time.monotonic()
                report = pool.inspect(font(fault.encode()))
                self.assertEqual(self.codes(report), [('inspect-failed', detail)])
                self.assertLess(time.monotonic() - started, 10)
                self.assertFalse(alive(worker), 'сбойный процесс убит')
                after = pool.inspect(font(name='Next'))
                self.assertEqual((after['kind'], after['skips']), ('font', []), 'следующая версия проверена')
                self.assertNotEqual(pool.process.pid, worker)  # type: ignore[union-attr]
        self.assertEqual(pool.starts, 1 + len(cases))

    def test_cpu_limit_per_version(self) -> None:
        pool = self.pool(timeout=30, cpu=1)
        started = time.monotonic()
        report = pool.inspect(font(b'FAULT:SPIN'))
        self.assertEqual(report['skips'][0]['code'], 'inspect-failed')
        self.assertIn('завершился', report['skips'][0]['detail'], 'SIGXCPU, а не ожидание 30 с')
        self.assertLess(time.monotonic() - started, 15)
        self.assertEqual(pool.inspect(font())['skips'], [])

    def test_request_and_memory_limits(self) -> None:
        pool = git_audit.InspectorPool(max_request=1024)
        self.addCleanup(pool.close)
        report = pool.inspect(font(b'x' * 2048))
        self.assertEqual(self.codes(report), [('inspect-failed', 'запрос больше лимита')])
        self.assertEqual(pool.starts, 0, 'слишком большой запрос не передаётся')
        starved = git_audit.InspectorPool(memory=8 * 1024 * 1024)
        self.addCleanup(starved.close)
        self.assertEqual(starved.inspect(font())['skips'][0]['code'], 'inspect-failed')

    def test_recycle(self) -> None:
        pool = git_audit.InspectorPool(recycle=3)
        self.addCleanup(pool.close)
        for _ in range(7):
            self.assertEqual(pool.inspect(font())['skips'], [])
        self.assertEqual(pool.starts, 3)

    def repository(self, files: dict[str, bytes], pool: git_audit.InspectorPool) -> GitAuditRepository:
        root = Path(tempfile.mkdtemp())
        self.addCleanup(subprocess.run, ['rm', '-rf', str(root)])
        env = {**os.environ, 'GIT_CONFIG_GLOBAL': os.devnull, 'GIT_CONFIG_NOSYSTEM': '1', 'GIT_AUTHOR_NAME': 'F',
               'GIT_AUTHOR_EMAIL': 'f@example.invalid', 'GIT_COMMITTER_NAME': 'F',
               'GIT_COMMITTER_EMAIL': 'f@example.invalid'}
        subprocess.run(['git', 'init', '-q', '-b', 'main', str(root)], env=env, check=True)
        for name, content in files.items():
            (root / name).write_bytes(content)
        subprocess.run(['git', '-C', str(root), 'add', '-A'], env=env, check=True)
        subprocess.run(['git', '-C', str(root), 'commit', '-qm', 'снимок'], env=env, check=True)
        return GitAuditRepository(root / '.git', env, inspector=lambda: pool)

    def test_audit_continues_and_publication_is_refused(self) -> None:
        pool = self.pool(timeout=3)
        files = {'a-clean.ttf': font(), 'b-crash.ttf': font(b'FAULT:CRASH'), 'c-marked.ttf': synth.sfnt({0: PERSON}),
                 'd-hang.ttf': font(b'FAULT:HANG'), 'e-clean.docx': synth.docx([['x']]), 'f-shot.png': synth.png()}
        result = MirrorAudit(self.repository(files, pool), RULES).run()
        skipped = {(item['path'], item['reason'], item['detail']) for item in result['skipped']}
        self.assertEqual(skipped, {('b-crash.ttf', 'inspect-failed', 'процесс разбора завершился (код 9)'),
                                   ('d-hang.ttf', 'inspect-failed', 'время разбора истекло'),
                                   ('f-shot.png', 'visual-review', 'видимое содержимое картинки не проверяется автоматически')})
        self.assertEqual({item['path'] for item in result['findings'] if AuditRules.blocking([item['rule']])},
                         {'c-marked.ttf'}, 'после сбоев остальные версии проверены')
        self.assertTrue(result['skipped'], 'есть пропуски: CLI публикации отклоняет кандидата (код 2)')
        self.assertIsNone(pool.process, 'по окончании аудита процесс закрыт')

    def test_cancelled_audit_stops_worker(self) -> None:
        pool = git_audit.InspectorPool()
        repository = self.repository({'a.ttf': font(), 'b.ttf': font(name='B'), 'c.ttf': font(name='C')}, pool)
        oids = list(repository.versions()[1])
        blobs = repository.blobs(oids)
        next(blobs)
        worker = pool.process.pid  # type: ignore[union-attr]
        self.assertTrue(alive(worker))
        blobs.close()
        self.assertFalse(alive(worker), 'закрытие генератора (отмена) завершает процесс')

        class Interrupt(AuditRules):
            def matches(self, text: str) -> list[str]:
                raise KeyboardInterrupt

        pool = git_audit.InspectorPool()
        repository = self.repository({'a.ttf': font(name='Interrupted')}, pool)
        workers: list[int] = []
        original = pool.start

        def start() -> None:
            original()
            workers.append(pool.process.pid)  # type: ignore[union-attr]
        pool.start = start  # type: ignore[method-assign]
        with self.assertRaises(KeyboardInterrupt):
            MirrorAudit(repository, Interrupt(*[getattr(RULES, name) for name in RULES.__dataclass_fields__])).run()
        self.assertEqual(len(workers), 1)
        self.assertFalse(alive(workers[0]), 'исключение в аудите завершает процесс')

    def test_parent_death_stops_worker(self) -> None:
        """Аудит убит (SIGTERM без обработчика или SIGKILL): процесс разбора не остаётся."""
        script = (f'import sys; sys.path.insert(0, {str(ROOT / "v2/host")!r}); import git_audit\n'
                  f'pool = git_audit.InspectorPool(command=[sys.executable, "-B", {str(FAKE)!r}, '
                  f'{str(ROOT / "v2/host")!r}, "60"], timeout=600)\n'
                  'pool.start(); print(pool.process.pid, flush=True)\n'
                  f'pool.inspect({font(b"FAULT:HANG")!r})\n')
        for signal_number in (signal.SIGTERM, signal.SIGKILL):
            with self.subTest(signal=signal_number.name):
                parent = subprocess.Popen([sys.executable, '-B', '-c', script], stdout=subprocess.PIPE, text=True)
                worker = int(parent.stdout.readline())  # type: ignore[union-attr]
                self.assertTrue(alive(worker))
                time.sleep(0.5)
                parent.send_signal(signal_number)
                parent.wait(timeout=30)
                parent.stdout.close()  # type: ignore[union-attr]
                deadline = time.monotonic() + 10
                while alive(worker) and time.monotonic() < deadline:
                    time.sleep(0.1)
                self.assertFalse(alive(worker))


if __name__ == '__main__':
    unittest.main()
