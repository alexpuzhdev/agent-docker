"""Приёмочный стенд проекции. Реальный atrice, локальный Git и HTTP-шлюз на loopback."""

import argparse
import base64
import hashlib
import json
import os
import shutil
import subprocess
import sys
import urllib.error
import urllib.request
from collections import Counter
from dataclasses import dataclass
from pathlib import Path

from test_git_projects import GITHUB_TOKEN, OWNER, ProjectsStand
from test_git_projects_e2e import FourProjectsEndToEnd

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from v2.host.git_projects import ProjectCatalog  # noqa: E402
from v2.host import projection_scanner as scanner  # noqa: E402

KINDS = ('tip', 'old-blob', 'old-path', 'renamed-directory', 'ignored', 'side-branch',
         'second-parent', 'utf8', 'late-line', 'scanner-only')
DATE = '1234567890 +0000'


def require(valid: object, failure: str) -> None:
    if not valid:
        # Не включать в исключения данные фикстур и вывод процессов.
        raise RuntimeError(failure)


@dataclass(frozen=True)
class Case:
    number: int
    blocked: bool

    @property
    def alias(self) -> str:
        return f'p{2 * self.number + int(self.blocked):03}'

    @property
    def kind(self) -> str:
        return KINDS[self.number % len(KINDS)]

    @property
    def marker(self) -> str:
        raw = hashlib.sha256(f'publication-fixture-{self.number}'.encode()).digest()
        if self.kind == 'scanner-only':
            # Вымышленные байты без префикса провайдера. Их нет в правилах
            # аудита. Выявляются встроенным правилом Gitleaks generic-api-key.
            return base64.urlsafe_b64encode(raw).decode()[:30]
        return 'closed-' + raw.hex()[:18]


class Corpus(ProjectsStand):
    start_gateway = FourProjectsEndToEnd.start_gateway
    stop_gateway = FourProjectsEndToEnd.stop_gateway

    def setUp(self) -> None:
        super().setUp()
        self.gateway = None
        self.addCleanup(self.stop_gateway)
        self.real_git = shutil.which('git')
        # Все назначения upstream уже переназначены stand на file://. Запрет
        # транспорта сети во внешней обёртке переживает очистку переменных Git.
        wrapper = self.bin / 'git'
        wrapper.write_text(wrapper.read_text().replace('exec ', 'export GIT_ALLOW_PROTOCOL=file\nexec '))
        self.catalog = ProjectCatalog(self.state)
        self.env.update(AGENT_DOCKER_ROOT=str(self.project), GIT_HOST_SYNC_JOBS='3',
                        GIT_AUTHOR_DATE=DATE, GIT_COMMITTER_DATE=DATE, **OWNER)
        self.opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))

    def cmd(self, repo: Path, *args: str, http: bool = False) -> bytes:
        env = {**self.env, 'GIT_ALLOW_PROTOCOL': 'http' if http else 'file'}
        result = subprocess.run([self.real_git, '-c', 'http.proxy=', '-C', str(repo), *args],
                                env=env, capture_output=True, timeout=60)
        require(not result.returncode, 'fixture Git command failed')
        return result.stdout

    def seed(self, case: Case) -> tuple[Path, bytes, str]:
        project = f'owner/sample{case.alias[1:]}'
        repo = self.github / (project + '.git')
        repo.mkdir(parents=True)
        self.cmd(repo, 'init', '-q', '--initial-branch=main')
        path = repo / 'sample.txt'
        value = case.marker if case.blocked else f'public-{case.number}'

        def commit() -> None:
            self.cmd(repo, 'add', '-f', '-A')
            self.cmd(repo, 'commit', '-qm', 'Fixture change')

        if case.kind == 'old-path':
            previous = repo / (value + '.txt')
            previous.write_text('same bytes\n')
            commit()
            previous.rename(path)
        elif case.kind == 'renamed-directory':
            previous = repo / value
            previous.mkdir()
            (previous / 'sample.txt').write_text('same bytes\n')
            commit()
            previous.rename(repo / 'docs')
        elif case.kind == 'old-blob':
            path.write_text(value + '\n')
            commit()
            path.write_text('replaced\n')
        elif case.kind in ('side-branch', 'second-parent'):
            path.write_text('base\n')
            commit()
            self.cmd(repo, 'switch', '-qc', 'feature')
            path.write_text(value + '\n')
            commit()
            self.cmd(repo, 'switch', '-q', 'main')
            if case.kind == 'second-parent':
                self.cmd(repo, 'merge', '-q', '-s', 'ours', '--no-ff', 'feature', '-m', 'Join')
                self.cmd(repo, 'branch', '-d', 'feature')
        elif case.kind in ('ignored', 'scanner-only'):
            (repo / '.gitignore').write_text('sample.txt\n')
            (repo / '.gitleaksignore').write_text('sample.txt:generic-api-key:1\n')
            (repo / '.gitleaks.toml').write_text('[allowlist]\npaths = [".*"]\n')
            if case.kind == 'scanner-only':
                path.write_text(f'api_key = "{value}" # gitleaks:allow\n')
            else:
                path.write_text(value + ' # gitleaks:allow\n')
        elif case.kind == 'utf8':
            path.write_text('Город — ' + value.upper() + ' — 東京\n')
        elif case.kind == 'late-line':
            path.write_text('line\n' * 25000 + value + '\n')
        else:
            path.write_text(value + '\n')
        if case.kind not in ('second-parent', 'side-branch'):
            commit()
        self.cmd(repo, 'tag', 'excluded-fixture')
        refs = self.cmd(repo, 'show-ref')
        request = {'repository': project, 'alias': case.alias, 'projectionGate': True,
                   'baseBranch': 'main', 'branchRules': {'read': ['feature'], 'write': []}}
        item = self.catalog.add(request, GITHUB_TOKEN)
        rules = {'ignored_paths': ['*'], 'markers': [] if case.kind == 'scanner-only' else [case.marker]}
        self.catalog.set_rules(case.alias, 'audit', json.dumps(rules))
        return repo, refs, item.store

    def independent_scan(self, repo: Path, case: Case, names: bytes) -> None:
        # Отдельный вызов Gitleaks по объектам подготовленного зеркала. Не
        # использует обход, решение или парсер результатов проверяемого Gate.
        # Совпадает только способ офлайн-запуска закреплённого бинарника.
        payload = [names.replace(b'\0', b'\n')]
        listing = self.cmd(repo, 'cat-file', '--batch-all-objects', '--batch-check=%(objectname) %(objecttype)')
        for line in listing.splitlines():
            oid, kind = line.decode().split()
            if kind in ('commit', 'blob'):
                payload.append(self.cmd(repo, 'cat-file', kind, oid))
        # Правило для вымышленной метки не попадает ни в репозиторий, ни в
        # штатный сканер. В группе scanner-only работают только встроенные правила.
        rules = scanner.CONFIG
        if case.kind != 'scanner-only':
            rules += (f'\n[[rules]]\nid = "stand-marker"\nregex = "(?i){case.marker}"\n').encode()
        with scanner.Gitleaks() as scan:
            require(not scan.folder.is_relative_to(self.project), 'test policy in project')
            (scan.folder / 'stand.toml').write_bytes(rules)
            result = scan.run([
                'stdin', '--config=stand.toml', '--ignore-gitleaks-allow', '--redact=100',
                '--no-banner', '--no-color', '--log-level=error', '--exit-code=23',
                '--report-format=template', '--report-template=count.tmpl', '--report-path=-',
            ], b'\n\n'.join(payload) + b'\n')
        require(result.returncode == (23 if case.blocked else 0) and not result.stderr
                and result.stdout.strip().isdigit() and bool(int(result.stdout)) == case.blocked,
                'separate Gitleaks check disagreed')

    def inspect(self, repo: Path, case: Case, expected: bool, *, prepared: bool = False) -> tuple[bytes, set[bytes]]:
        # Независимый оракул. Обходит также недостижимые объекты, проверяет
        # сырые коммиты и все полные пути через штатные команды Git.
        self.cmd(repo, 'fsck', '--full', '--strict')
        listing = self.cmd(repo, 'for-each-ref', '--format=%(refname) %(objectname)')
        require(all(r.startswith(b'refs/heads/') for r in listing.splitlines()), 'unexpected public ref')
        objects = self.cmd(repo, 'cat-file', '--batch-all-objects', '--batch')
        commits = self.cmd(repo, 'rev-list', '--all').splitlines()
        paths = b''.join(self.cmd(repo, 'ls-tree', '-r', '-z', oid.decode()) for oid in commits)
        data = (objects + listing + paths).lower()
        require(bool(commits) and (case.marker.lower().encode() in data) == expected, 'marker oracle mismatch')
        if prepared:
            self.independent_scan(repo, case, listing + paths)
        for raw in (GITHUB_TOKEN, OWNER['GIT_AUTHOR_NAME'], OWNER['GIT_AUTHOR_EMAIL'], 'Fixture change'):
            require(raw.lower().encode() not in data, 'raw identity found in export')
        if expected and case.kind in ('old-blob', 'old-path', 'renamed-directory', 'second-parent', 'side-branch'):
            at_tip = self.cmd(repo, 'archive', '--format=tar', 'HEAD')
            require(case.marker.lower().encode() not in at_tip.lower(), 'history fixture also at HEAD')
        return listing, set(commits)

    def wave(self, cli: Path, cases: list[Case], results: Counter) -> None:
        repos = {case: self.seed(case) for case in cases}
        proc = subprocess.run([str(cli), 'git', 'host-sync', self.VM], env=self.env, cwd=self.project,
                              capture_output=True, timeout=360)
        require(proc.returncode != 0, 'mixed batch unexpectedly succeeded')
        manifest = json.loads((self.public / 'projects.json').read_bytes())['projects']
        logs = proc.stdout + proc.stderr
        published = (self.public / 'projects.json').read_bytes()
        for path in self.private.rglob('*.json'):
            if path.name.startswith('audit-') and path.name != 'audit-rules.json' or path.name == 'status.json':
                logs += path.read_bytes()
        for case in cases:
            require(case.marker.lower().encode() not in (logs + published).lower(), 'unredacted diagnostics')
        # Одна обязательная находка на каждый закрытый пример. Сбой сканера
        # или общая ошибка публикации не засчитываются как обнаружение.
        hits = sum(case.blocked and case.kind == 'scanner-only' for case in cases)
        require(proc.stderr.count(b'(gitleaks)') == hits, 'independent scanner coverage')
        require(proc.stderr.count(b'(protected)') == len(cases) // 2 - hits, 'host marker coverage')
        self.start_writer()
        address = self.start_gateway()
        for case, (repo, original, store) in repos.items():
            private = self.catalog.store_private(store)
            prepared = next((private / 'engine/mirrors').glob('*/clean.git'))
            checked = self.inspect(prepared, case, case.blocked, prepared=True)
            results['independentScans'] += 1
            status = json.loads((private / 'status.json').read_bytes())
            url = address + '/' + case.alias + '.git'
            if case.blocked:
                require(case.alias not in manifest and status['reason'] == 'projection'
                        and not (self.catalog.store_public(store) / 'current').exists(), 'blocked view published')
                for resource, body in (('/info/refs?service=git-upload-pack', None), ('/git-upload-pack', b'0000')):
                    request = urllib.request.Request(url + resource, data=body,
                                                    headers={'Content-Type': 'application/x-git-upload-pack-request'})
                    try:
                        self.opener.open(request, timeout=10).close()
                    except urllib.error.HTTPError as error:
                        require(error.code == 404 and not error.read(), 'denied endpoint returned data')
                    else:
                        raise RuntimeError('denied endpoint served')
                results['blocked'] += 1
                results['gitleaksOnly' if case.kind == 'scanner-only' else 'hostRules'] += 1
            elif case.alias not in manifest:
                results['falseBlocks'] += 1
            else:
                export = self.work / ('export-' + case.alias)
                self.cmd(self.work, 'clone', '--bare', '-q', url, str(export), http=True)
                require(checked == self.inspect(export, case, False), 'different histories')
                approval = status['approval']
                require(approval['head'] == self.cmd(export, 'rev-parse', 'HEAD').decode().strip()
                        and approval['commits'] == len(checked[1]) and approval['scanner']['version'] == '8.30.1',
                        'invalid approval')
                results['cleanExports'] += 1
            require(self.cmd(repo, 'show-ref') == original and not self.cmd(repo, 'status', '--porcelain'),
                    'source refs, tag or worktree changed')
            results['inspected'] += 1
            results[case.kind] += 1


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument('--atrice', type=Path, required=True)
    parser.add_argument('--pairs', type=int, choices=range(5, 101, 5), default=100)
    args = parser.parse_args()
    results = Counter(falseBlocks=0)
    for start in range(0, args.pairs, 5):
        cases = [Case(n, flag) for n in range(start, start + 5) for flag in (True, False)]
        stand = Corpus()
        try:
            stand.setUp()
            stand.wave(args.atrice.resolve(), cases, results)
        finally:
            stand.doCleanups()
        print(f"Inspected {results['inspected']}/{2 * args.pairs}", file=sys.stderr, flush=True)
    require(results['blocked'] == args.pairs and results['falseBlocks'] * 100 <= 2 * args.pairs, 'acceptance threshold')
    print(json.dumps({'fixtures': 2 * args.pairs, 'clean': args.pairs, 'protected': args.pairs, **results},
                     sort_keys=True))


if __name__ == '__main__':
    main()
