import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from v2.host.git_audit import AuditRules, GitAuditRepository, MirrorAudit


ROOT = Path(__file__).resolve().parents[2]


class GitAuditTest(unittest.TestCase):
    def test_audits_old_versions_without_printing_secret_values(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            state = Path(temporary)
            vm = state / 'vm-05'
            public = vm / 'git-host-public'
            private = vm / 'git-host-private'
            provider = vm / 'git'
            clean = public / 'view-abcdefgh12' / 'clean.git'
            for directory in (clean, private, provider):
                directory.mkdir(parents=True)
            seed = state / 'seed'
            fixture_token = 'glpat-' + 'a' * 24
            assigned_token = 'fixture-' + 'b' * 24
            env = dict(os.environ, GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_NOSYSTEM='1',
                       GIT_AUTHOR_NAME='Fixture', GIT_AUTHOR_EMAIL='fixture@example.invalid',
                       GIT_COMMITTER_NAME='Fixture', GIT_COMMITTER_EMAIL='fixture@example.invalid')

            def git(*args: str) -> str:
                process = subprocess.run(['git', *args], env=env, text=True, capture_output=True, check=True)
                return process.stdout.strip()

            git('init', '-q', '--initial-branch=main', str(seed))
            (seed / 'CHANGELOG.md').write_text('Релиз\nhttps://gitlab.fixture.invalid/team/example\n')
            (seed / 'ignore.txt').write_text('https://gitlab.fixture.invalid\n')
            (seed / 'blob').write_bytes(b'\0' + fixture_token.encode())
            (seed / 'config.cfg').write_text(
                fixture_token + '\nhttps://registry.fixture.invalid/simple\n'
                'https://fixed:$REGISTRY_PASS@registry.fixture.invalid\n'
            )
            (seed / (assigned_token + '.txt')).write_text(assigned_token + '\n')
            git('-C', str(seed), 'add', '-A')
            git('-C', str(seed), 'commit', '-qm', 'История')
            old = git('-C', str(seed), 'rev-parse', 'HEAD')
            (seed / 'CHANGELOG.md').unlink()
            (seed / 'config.cfg').write_text('пустая конфигурация\n')
            git('-C', str(seed), 'add', '-A')
            git('-C', str(seed), 'commit', '-qm', 'Текущая версия')
            git('-C', str(seed), 'branch', 'reference')
            git('-C', str(seed), 'branch', assigned_token)
            git('init', '-q', '--bare', '--initial-branch=main', str(clean))
            git('-C', str(clean), 'fetch', '-q', str(seed), 'refs/heads/*:refs/heads/*')
            (public / 'current').write_text('view-abcdefgh12\n')
            (provider / 'repository.json').write_text(json.dumps({
                'origin': 'https://gitlab.fixture.invalid', 'project': 'team/example', 'token': assigned_token,
            }))
            rules = private / 'audit-rules.json'
            rules.write_text(json.dumps({
                'domains': ['registry.fixture.invalid'], 'ignored_paths': ['ignore.txt'],
            }))
            result = subprocess.run(
                ['bash', str(ROOT / 'v2/manage.sh'), 'vm-git-audit'],
                env=dict(env, VM='vm-05', V2_STATE_DIR=str(state)),
                text=True, capture_output=True,
            )
            self.assertEqual(result.returncode, 0, result.stderr)
            report = (private / 'audit-report.json').read_text()
            report_data = json.loads(report)
            self.assertEqual(set(report_data['heads']), {'main', 'reference', '[скрыто] (1)'})
            self.assertEqual(report_data['commits'], 2)
            self.assertIn({'path': 'CHANGELOG.md', 'commit': old, 'line': 2, 'rule': 'domain'},
                          report_data['findings'])
            self.assertIn({'path': 'config.cfg', 'commit': old, 'line': 1, 'rule': 'access-token'},
                          report_data['findings'])
            self.assertIn({'path': 'config.cfg', 'commit': old, 'line': 2, 'rule': 'domain'},
                          report_data['findings'])
            self.assertNotIn('ignore.txt', report)
            self.assertIn({'path': '[скрыто]', 'commit': old, 'line': 1, 'rule': 'assigned-token'},
                          report_data['findings'])
            self.assertIn({'path': 'config.cfg', 'commit': old, 'line': 3, 'rule': 'url-credentials-template'},
                          report_data['findings'])
            self.assertNotIn(fixture_token, report + result.stdout + result.stderr)
            self.assertNotIn(assigned_token, report + result.stdout + result.stderr)
            self.assertIn({'path': 'blob', 'commit': old, 'reason': 'binary'},
                          [{key: item[key] for key in ('path', 'commit', 'reason')} for item in report_data['skipped']])
            self.assertEqual(json.loads(rules.read_text())['ignored_paths'], ['ignore.txt'])
            fresh_only = GitAuditRepository(clean, env, old + '..refs/heads/main')
            incoming = MirrorAudit(fresh_only, AuditRules.load({}, {})).run()
            self.assertEqual(incoming['commits'], 1)
            self.assertEqual(incoming['skipped'], [])
            self.assertEqual(incoming['findings'], [])



class PublicProviderHostTest(unittest.TestCase):
    """Узкое исключение для публичного github.com (решение владельца).

    Значения, похожие на секреты, собираются во время выполнения: сам тест не
    должен давать находок в зеркале Atrice.
    """

    SETTINGS = {'provider': 'github', 'origin': 'https://github.com', 'repository': 'acme-private/core',
                'token': 'fixture-' + 'c' * 24}

    def rules(self, saved: dict[str, object] | None = None, **settings: object) -> AuditRules:
        return AuditRules.load(saved or {}, {**self.SETTINGS, **settings}).strict()

    def test_public_mentions_are_reported_but_do_not_block(self) -> None:
        rules = self.rules()
        for line in ('const github = "https://github.com";', "host == 'github.com' or host.endswith('.github.com')",
                     'https://github.com/owner/name', 'https://api.github.com/repos/other/project',
                     "'origin': 'https://github.com:443'", 'git@github.com:other/tool.git', 'https://www.github.com',
                     'https://GitHub.com/Owner/Name'):
            with self.subTest(line=line):
                found = rules.matches(line)
                self.assertEqual(found, ['public-provider-host'])
                self.assertEqual(AuditRules.blocking(found), [])

    def test_private_links_secrets_and_other_domains_still_block(self) -> None:
        rules = self.rules({'domains': ['corp.example'], 'markers': ['project-zebra']})
        token = 'ghp_' + 'A' * 36
        cases = {
            'https://github.com/acme-private/core': {'domain', 'marker'},
            'https://github.com/acme-private/other-repo': {'domain'},
            'https://github.com/Acme-Private/other-repo/issues/1': {'domain'},
            'git@github.com:acme-private/infra.git': {'domain'},
            'https://acme-private.github.com/x': {'domain'},
            'https://github.com/orgs/acme-private/teams': {'domain'},
            'see https://github.com/other/x and https://github.com/acme-private/y': {'domain'},
            'https://github.com/other/x ' + token: {'public-provider-host', 'access-token'},
            'https://user:' + 'pw-fixture' + '@github.com/other/x': {'public-provider-host', 'url-credentials'},
            'https://github.com and https://git.corp.example/x': {'domain'},
            'https://github.com/other/project-zebra': {'public-provider-host', 'marker'},
            'https://evil' + 'github.com/x': {'domain'},
            'https://github.com.' + 'evil.invalid/x': {'domain'},
            '-----BEGIN ' + 'PRIVATE KEY----- https://github.com': {'public-provider-host', 'private-key'},
        }
        for line, expected in cases.items():
            with self.subTest(case=sorted(expected)):
                found = rules.matches(line)
                self.assertEqual(set(found), expected)
                self.assertTrue(AuditRules.blocking(found))

    def test_query_fragment_and_encoding_do_not_hide_private_path(self) -> None:
        """Регрессия ревью 0003: владелец после ?, # или в кодированном виде."""
        rules = self.rules()
        private = (
            'https://github.com/acme-private?tab=repositories',
            'https://github.com/acme-private#readme',
            'https://github.com/acme-private/infra?plain=1#L10',
            'https://github.com/acme-private.git',
            'https://github.com:443/acme-private/infra',
            'https://github.com?org=acme-private',
            'https://github.com#acme-private',
            'https://github.com/search?q=org%3Aacme-private',
            'https://github.com/x?next=%2Facme-private%2Finfra',
            'https://github.com/x?next=%252Facme-private',
            'https://github.com/%61cme-private/infra',
            'https://github.com/x;acme-private',
            'https://github.com/x,acme-private',
            'https://github.com/x&acme-private',
            'github.com\\acme-private\\infra',
            'git@github.com:acme-private?x',
            'git@github.com:acme-private#x',
            'ssh://git@github.com/acme-private/infra.git',
            'acme-private@github.com:infra.git',
            'https://acme-private@github.com/other/x',
            'https://github.com/other/x,https://github.com/acme-private',
        )
        for line in private:
            with self.subTest(line=line):
                found = rules.matches(line)
                self.assertEqual(found, ['domain'])
                self.assertTrue(AuditRules.blocking(found))
        # Узкое исключение сохраняется: query и fragment без владельца не блокируют.
        for line in ('https://github.com/other/x?tab=readme#install', 'https://github.com?q=search',
                     'https://github.com/other/x.', 'git@github.com:other/tool.git#main',
                     'https://github.com/search?q=acme%20widgets', 'https://github.com/acme-privateer/x',
                     'https://github.com/a,https://github.com/b;git@github.com:c/d'):
            with self.subTest(line=line):
                self.assertEqual(rules.matches(line), ['public-provider-host'])

    def test_exception_applies_only_to_public_github_destination(self) -> None:
        listed = self.rules({'domains': ['github.com']})
        self.assertEqual(listed.matches('https://github.com'), ['domain'], 'домен, указанный оператором, не исключается')
        gitlab = self.rules(provider='gitlab', origin='https://gitlab.com', project='group/app')
        self.assertEqual(gitlab.matches('https://gitlab.com/other/x'), ['domain'])
        internal = self.rules(provider='gitlab', origin='https://git.corp.example', project='group/app')
        self.assertEqual(internal.matches('https://git.corp.example/group'), ['domain'])
        self.assertEqual(internal.public_hosts, ())

    def test_candidate_publication_gate(self) -> None:
        """Кандидат с публичными упоминаниями проходит, с приватной ссылкой — нет."""
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            env = dict(os.environ, GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_NOSYSTEM='1',
                       GIT_AUTHOR_NAME='Fixture', GIT_AUTHOR_EMAIL='fixture@example.invalid',
                       GIT_COMMITTER_NAME='Fixture', GIT_COMMITTER_EMAIL='fixture@example.invalid')
            settings = root / 'repository.json'
            settings.write_text(json.dumps(self.SETTINGS))
            rules = root / 'audit-rules.json'
            rules.write_text('{}\n')
            public = root / 'public'
            public.mkdir()

            def candidate(name: str, text: str) -> subprocess.CompletedProcess[str]:
                seed = root / f'seed-{name}'
                clean = root / f'view-{name:0<10}' / 'clean.git'
                subprocess.run(['git', 'init', '-q', '--initial-branch=main', str(seed)], env=env, check=True)
                (seed / 'code.py').write_text(text)
                subprocess.run(['git', '-C', str(seed), 'add', '-A'], env=env, check=True)
                subprocess.run(['git', '-C', str(seed), 'commit', '-qm', 'Снимок'], env=env, check=True)
                subprocess.run(['git', 'clone', '-q', '--bare', str(seed), str(clean)], env=env, check=True)
                return subprocess.run(
                    [sys.executable, str(ROOT / 'v2/host/git_audit.py'), str(public), str(settings), str(rules),
                     str(root / f'report-{name}.json'), '--candidate', str(clean)],
                    env=env, text=True, capture_output=True)

            public_only = candidate('public', "GITHUB = 'https://github.com'\nURL = 'https://github.com/owner/name'\n")
            self.assertEqual(public_only.returncode, 0, public_only.stdout + public_only.stderr)
            report = json.loads((root / 'report-public.json').read_text())
            self.assertEqual({item['rule'] for item in report['findings']}, {'public-provider-host'})
            private = candidate('private', "DOCS = 'https://github.com/acme-private/handbook'\n")
            self.assertEqual(private.returncode, 2)
            self.assertNotIn('handbook', private.stdout + private.stderr)



if __name__ == '__main__':
    unittest.main()
