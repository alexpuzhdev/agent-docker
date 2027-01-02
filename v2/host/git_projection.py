"""Проверка подготовленного bare-репозитория до публикации. Только на хосте."""

import hashlib
import json
import os
import re
import subprocess
from collections.abc import Iterator
from pathlib import Path
from typing import Any

if __package__:
    from . import git_audit, projection_scanner
    from .projection_scanner import Denied, Gitleaks
else:
    import git_audit
    import projection_scanner
    from projection_scanner import Denied, Gitleaks

LIMIT = 2 * 1024 * 1024
MAX_OBJECTS = 100_000
MAX_BYTES = 128 * 1024 * 1024
MAX_PATHS = 250_000
SHA = re.compile(r'[0-9a-f]{40}')
REF_FORMAT = '--format=%(refname) %(objectname) %(objecttype) %(symref)'
# Положительный список текстовых форматов. Расширение само по себе ничего
# не разрешает: содержимое всех версий проверяется независимо от пути.
TEXT_SUFFIXES = frozenset("""
    .txt .md .rst .adoc .csv .tsv .tex .org .log .py .pyi .js .jsx .cjs .mjs .ts .tsx .css .scss .html
    .htm .xml .svg .json .jsonl .yaml .yml .toml .ini .conf .cfg .properties .sql .graphql .proto .go
    .mod .sum .rs .lock .sh .bash .zsh .fish .ps1 .bat .c .h .cc .cpp .hpp .java .kt .swift .rb .php
    .lua .pl .r .cs .dart .vue .svelte .bzl .cmake .mk .gradle .service .rules .patch .diff .example
    .env .sample .in .po .pot .tf .hcl .ex .exs .erl .scala .clj .nix .zig .m .mm .sass .less
""".split())
TEXT_NAMES = frozenset("""
    readme license licence copying notice authors changelog contributing security makefile dockerfile
    containerfile gemfile rakefile procfile justfile .gitattributes .gitignore .gitkeep .gitconfig
    .gitleaksignore .dockerignore .editorconfig .env .npmrc .nvmrc .prettierrc .eslintrc .python-version
""".split())
CONTROL = re.compile(rb'[\x01-\x08\x0b\x0c\x0e-\x1f\x7f]')
LFS = re.compile(rb'(?im)^[ \t]*(?:version[ \t]+https?://(?:git-lfs\.github\.com|hawser\.github\.com)/spec/'
                 rb'|oid[ \t]+sha256:[a-f0-9]{64}\b)|\bfilter[ \t]*=[ \t]*lfs\b')
UNSUPPORTED = (b'%PDF-', b'PK\x03\x04', b'GIF87a', b'GIF89a', b'Rar!', b'BZh', b'!<arch>',
               b'# Sphinx inventory version', b'-----BEGIN PGP MESSAGE-----')


def digest(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def implementation() -> str:
    files = (__file__, git_audit.__file__, projection_scanner.__file__, Path(__file__).parents[1] / 'git-mirror.py')
    return digest(''.join(digest(Path(name).read_bytes()) for name in files).encode())


def scanner_pin() -> dict[str, str]:
    return {'version': projection_scanner.VERSION, 'sha256': projection_scanner.BINARY_SHA256}


def text(data: bytes) -> str:
    if len(data) > LIMIT:
        raise Denied('too-large')
    if b'\0' in data:
        raise Denied('nul')
    if CONTROL.search(data):
        raise Denied('unsupported')
    try:
        return data.decode('utf-8')
    except UnicodeDecodeError:
        raise Denied('encoding') from None


def object_id(value: str) -> str:
    if not SHA.fullmatch(value):
        raise Denied('object-id')
    return value


class Repository:
    def __init__(self, path: Path) -> None:
        self.path = path
        self.env = {'PATH': os.environ['PATH'], 'GIT_CONFIG_GLOBAL': os.devnull, 'GIT_CONFIG_NOSYSTEM': '1',
                    'GIT_ALLOW_PROTOCOL': 'file', 'GIT_NO_REPLACE_OBJECTS': '1', 'GIT_NO_LAZY_FETCH': '1',
                    'GIT_TERMINAL_PROMPT': '0', 'LC_ALL': 'C'}

    def git(self, *args: str, data: bytes = b'') -> bytes:
        result = subprocess.run(['git', '--git-dir', str(self.path), *args], input=data, capture_output=True,
                                env=self.env, timeout=30)
        if result.returncode or result.stderr:
            raise Denied('git')
        return result.stdout

    def refs(self) -> tuple[str, dict[str, str], str]:
        if (self.path.is_symlink() or self.git('rev-parse', '--is-bare-repository') != b'true\n'
                or any(os.path.lexists(self.path / name) for name in
                       ('shallow', 'info/grafts', 'objects/info/alternates', 'objects/info/http-alternates'))):
            raise Denied('incomplete')
        head = self.git('symbolic-ref', '--no-recurse', 'HEAD')
        listing = self.git('for-each-ref', '--sort=refname', REF_FORMAT)
        refs = {}
        for line in listing.decode().splitlines():
            ref, oid, kind, target = line.split(' ')
            if not ref.startswith('refs/heads/') or kind != 'commit' or target:
                raise Denied('unexpected-ref')
            refs[ref[11:]] = object_id(oid)
        base = head.decode().rstrip('\n').removeprefix('refs/heads/')
        if base not in refs or len(refs) > 256 or head != f'refs/heads/{base}\n'.encode():
            raise Denied('head')
        return base, refs, digest(head + listing)

    def objects(self, tips: set[str]) -> Iterator[tuple[str, bytes, bytes]]:
        # Не полагаемся на выбор имени в rev-list, diff, .gitignore, mailmap
        # или checkout. Возвращаем ровно все объекты за закреплёнными SHA.
        query = ''.join(oid + '\n' for oid in sorted(tips)).encode()
        names = self.git('rev-list', '--objects', '--no-object-names', '--stdin', data=query)
        if not names or len(names) > MAX_OBJECTS * 41:
            raise Denied('object-limit')
        headers = self.git('cat-file', '--batch-check', data=names).splitlines()
        ids = names.splitlines()
        if len(headers) != len(ids):
            raise Denied('incomplete')
        group = []
        size = total = 0
        for oid, header in zip(ids, headers):
            name, kind, count = header.split()
            length = int(count)
            if name != oid or kind not in (b'blob', b'tree', b'commit') or length < 0:
                raise Denied('object-type')
            if length > LIMIT:
                raise Denied('too-large')
            total += length
            if total > MAX_BYTES:
                raise Denied('byte-limit')
            group.append((oid, kind, length, header))
            size += length
            if size >= 4 * LIMIT or len(group) >= 512:
                yield from self.batch(group)
                group, size = [], 0
        if group:
            yield from self.batch(group)

    def batch(self, entries: list[tuple[bytes, bytes, int, bytes]]) -> Iterator[tuple[str, bytes, bytes]]:
        raw = self.git('cat-file', '--batch', data=b''.join(name + b'\n' for name, *_ in entries))
        offset = 0
        for oid, kind, size, header in entries:
            if not raw.startswith(header + b'\n', offset):
                raise Denied('incomplete')
            offset += len(header) + 1
            data = raw[offset:offset + size]
            offset += size
            if raw[offset:offset + 1] != b'\n':
                raise Denied('incomplete')
            offset += 1
            # Формат объекта Git SHA-1, сверяем идентичность прочитанных байтов.
            actual = hashlib.sha1(kind + b' ' + str(size).encode() + b'\0' + data).hexdigest()
            if actual != oid.decode():
                raise Denied('object-changed')
            yield actual, kind, data
        if offset != len(raw):
            raise Denied('extra-data')


def check_mode(mode: bytes) -> None:
    if mode == b'120000':
        raise Denied('symlink')
    if mode == b'160000':
        raise Denied('submodule')
    if mode not in (b'100644', b'100755'):
        raise Denied('mode')


def check_source_modes(source: Repository, root: str) -> None:
    for record in source.git('ls-tree', '-r', '-z', object_id(root)).split(b'\0'):
        if record:
            info, name = record.split(b'\t', 1)
            check_mode(info.split()[0])
            if name.rsplit(b'/', 1)[-1].lower() == b'.gitmodules':
                raise Denied('submodule')


def projected_heads(engine: Path, settings: dict[str, Any], verify: bool = False) -> tuple[dict[str, str], list[str]]:
    """Проверяем также режимы, которые исходный проектор удаляет до аудита."""
    branches = json.loads((engine / 'state.json').read_bytes())['branches']
    aliases = settings.get('chatRefs')
    refs = {aliases[name] if aliases else name: object_id(entry['clean']) for name, entry in branches.items()}
    bases = sorted({object_id(entry['base']) for entry in branches.values()})
    if not refs or len(refs) != len(branches):
        raise Denied('branches')
    source = Repository(engine / 'source.git')
    history = bool(settings.get('readBranches') or settings.get('branchRules'))
    _, clean, _ = Repository(engine / 'clean.git').refs()
    if clean != {name: entry['clean'] for name, entry in branches.items()}:
        raise Denied('revision')
    raw = source.git('for-each-ref', '--format=%(refname:strip=2) %(objectname)', 'refs/source/').decode()
    original = dict(line.split(' ') for line in raw.splitlines())
    for name, entry in branches.items():
        if history:
            branch = 'main' if name == 'work' and not entry['upstream'] else name
        else:
            branch = 'head' if name == 'main' else ('write' if entry['upstream'] else 'base')
        if original.get(branch) != entry['base']:
            raise Denied('source-revision')
    if verify:
        return refs, bases
    if history:
        if (engine / 'source.git/shallow').exists():
            raise Denied('incomplete')
        roots = set(source.git('log', '--no-show-signature', '--format=%T', *bases).decode().splitlines())
    else:
        # В режиме снимков upstream намеренно неглубокий. Вся связанная
        # история выданных снимков проверяется ниже в итоговом clean.git.
        roots = set(bases)
    if not roots or len(roots) > MAX_OBJECTS:
        raise Denied('history-limit')
    for root in roots:
        check_source_modes(source, root)
    return refs, bases


class Gate:
    def __init__(self, settings: dict[str, Any], private: Path, policy: str) -> None:
        if settings.get('projectionGate') is not True:
            raise Denied('policy')
        rules = private / 'audit-rules.json'
        saved = json.loads(rules.read_bytes()) if rules.exists() else {}
        self.rules = git_audit.AuditRules.load(saved, settings).strict()
        filters = private / 'filter-rules.json'
        if not filters.is_file() and (private / 'filter-required').exists():
            raise Denied('filter')
        content = json.loads(filters.read_bytes()) if filters.exists() else {}
        self.markers = tuple(item['from'].encode() for item in content.get('replace', []))
        self.policy = policy

    def check(self, data: bytes, scanner: Gitleaks) -> None:
        value = text(data)
        if any(marker in data for marker in self.markers) or self.rules.blocking(self.rules.matches(value)):
            raise Denied('protected')
        scanner.add(data)

    def paths(self, roots: set[str], trees: dict[str, bytes], blobs: set[str], scanner: Gitleaks) -> None:
        # Один и тот же объект может быть виден под разными именами. Ключ
        # обхода включает префикс, даже если всё поддерево переименовано.
        todo = [(b'', tree) for tree in roots]
        seen = set()
        count = 0
        while todo:
            prefix, tree = todo.pop()
            if (prefix, tree) in seen:
                continue
            seen.add((prefix, tree))
            entries = trees[tree]
            index = 0
            while index < len(entries):
                end = entries.index(b'\0', index)
                mode, name = entries[index:end].split(b' ', 1)
                oid = object_id(entries[end + 1:end + 21].hex())
                index = end + 21
                path = prefix + name
                count += 1
                if count > MAX_PATHS or len(path) > 4096 or b'/' in name or b'\n' in name or b'\r' in name:
                    raise Denied('path')
                self.check(path, scanner)
                if mode == b'40000':
                    todo.append((path + b'/', oid))
                    continue
                check_mode(mode)
                leaf = text(name).lower()
                if leaf == '.gitmodules':
                    raise Denied('submodule')
                if oid not in blobs or (leaf not in TEXT_NAMES and Path(leaf).suffix not in TEXT_SUFFIXES):
                    raise Denied('unsupported')

    def inspect(self, repo: Path, expected: dict[str, str], base: str, access: object = None) -> dict[str, Any]:
        git = Repository(repo)
        head, refs, fingerprint = git.refs()
        if refs != expected or head != base:
            raise Denied('revision')
        if git.git('fsck', '--strict', '--full', '--no-reflogs', '--unreachable', '--no-progress'):
            raise Denied('unexpected-objects')
        commits: dict[str, str] = {}
        trees: dict[str, bytes] = {}
        blobs: set[str] = set()
        with Gitleaks() as scan:
            if access is not None:
                self.check(json.dumps(access, ensure_ascii=False, sort_keys=True).encode(), scan)
            for name in sorted(refs):
                self.check(name.encode(), scan)
            for oid, kind, data in git.objects(set(refs.values())):
                if kind == b'tree':
                    trees[oid] = data
                elif kind == b'commit':
                    # Сырой объект включает автора, коммитера, все заголовки
                    # и полное сообщение независимо от .mailmap и перекодировки.
                    self.check(data, scan)
                    commits[oid] = object_id(data.split(b'\n', 1)[0].removeprefix(b'tree ').decode())
                else:
                    if LFS.search(data):
                        raise Denied('lfs')
                    if data.removeprefix(b'\xef\xbb\xbf').lstrip().startswith(UNSUPPORTED):
                        raise Denied('unsupported')
                    self.check(data, scan)
                    blobs.add(oid)
            self.paths(set(commits.values()), trees, blobs, scan)
        if git.refs() != (head, refs, fingerprint):
            raise Denied('revision')
        # Дополнительная отметка для отказа при утрате полей манифеста.
        # Она не является разрешением и хранится вне Git.
        (repo.parent / '.projection-required').write_text(fingerprint + '\n')
        return {
            'generation': repo.parent.name, 'refsSha256': fingerprint, 'policySha256': self.policy,
            'scanner': scanner_pin(), 'head': refs[head], 'tips': sorted(set(refs.values())),
            'accessSha256': digest(json.dumps(access, ensure_ascii=False, sort_keys=True).encode()),
            'trees': sorted({commits[oid] for oid in refs.values()}), 'commits': len(commits),
            'blobs': len(blobs), 'scannedBytes': scan.scanned,
        }


def approved(repo: Path, approval: dict[str, Any], policy: str, access: object = None) -> bool:
    """Разрешение действует лишь для того же поколения, правил и полных SHA."""
    try:
        if (not isinstance(approval, dict) or approval.get('generation') != repo.parent.name
                or approval.get('policySha256') != policy
                or approval.get('scanner') != scanner_pin()):
            return False
        if digest(json.dumps(access, ensure_ascii=False, sort_keys=True).encode()) != approval.get('accessSha256'):
            return False
        git = Repository(repo)
        head, refs, fingerprint = git.refs()
        tips = sorted(set(refs.values()))
        trees = git.git('log', '--no-walk', '--no-show-signature', '--format=%T', *tips).decode().splitlines()
        return (fingerprint == approval.get('refsSha256') and approval.get('head') == refs[head]
                and (repo.parent / '.projection-required').read_bytes() == (fingerprint + '\n').encode()
                and tips == approval.get('tips') and len(trees) == len(tips)
                and sorted(set(trees)) == approval.get('trees'))
    except (OSError, ValueError, TypeError, Denied, subprocess.SubprocessError):
        return False
