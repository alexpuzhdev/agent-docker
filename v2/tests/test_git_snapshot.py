import json
import sys
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).parent))

import test_chat_git
from test_git_projects import GITHUB_TOKEN, ProjectsStand


class TransferTest(ProjectsStand):
    def setUp(self) -> None:
        super().setUp()
        self.env["ATRICE_HANDOFF_ONLY"] = "1"
        self.git('-C', str(self.alpha), 'branch', 'release/confidential', 'main')
        self.git('-C', str(self.alpha), 'branch', 'release/unused', 'main')
        self.settings('add', request={
            'provider': 'github', 'repository': 'owner/alpha', 'baseBranch': 'main',
            'branchRules': {'write': [], 'read': ['release/*']},
        }, token=GITHUB_TOKEN)
        self.sync()
        self.request = {'source': self.VM, 'project': 'p1', 'branches': ['release/confidential']}

    def call(self, operation: str, vm: str = 'vm-07', ok: bool = True, **data: Any) -> dict[str, Any]:
        result = self.manage('vm-chat-snapshot', operation, stdin=json.dumps(data),
                             extra={'VM': vm, 'FAKE_GATEWAY': 'mirror', 'FAKE_STATE': str(self.state_root / vm)})
        self.assertNotIn(GITHUB_TOKEN, result.stdout + result.stderr)
        self.assertEqual(result.returncode == 0, ok, result.stderr)
        return json.loads(result.stdout) if ok else {}

    def test_share_selected_heads_across_guests_without_owner(self) -> None:
        target = self.state_root / 'vm-08'
        target.mkdir()
        for name in ('resources', 'upstream'):
            (target / name).write_bytes((self.state / name).read_bytes())
        options = self.call('list', 'vm-08', source=self.VM)['projects']
        self.assertIn('release/confidential', options[0]['branches'])
        view = self.call('preview', 'vm-08', **self.request)
        self.assertFalse((target / 'git-host-public/projects.json').exists())
        sent = self.call('share', 'vm-08', **self.request, revision=view['revision'])
        self.assertEqual(sent, self.call('share', 'vm-08', **self.request, revision=view['revision']))
        self.assertNotIn('confidential', json.dumps(sent))
        manifest = target / 'git-host-public/projects.json'
        entry = json.loads(manifest.read_text())['projects'][sent['alias']]
        self.assertEqual(entry['access']['write'], ['handoff/*'])
        self.assertNotIn('confidential', manifest.read_text())
        self.assertNotIn('owner', manifest.read_text())
        folder = manifest.parent / 'projects' / entry['store']
        repo = folder / (folder / 'current').read_text().strip() / 'clean.git'
        self.assertEqual(set(self.heads(repo)), {'refs/heads/main', 'refs/heads/read-01'})
        self.assertNotIn('CODEOWNERS', self.git('-C', str(repo), 'ls-tree', '-r', 'HEAD'))
        self.assertNotIn('Внутреннее сообщение', self.git('-C', str(repo), 'log', '--all'))
        self.assertFalse((target / 'git-host-private/chat.json').exists())
        self.assertNotIn(GITHUB_TOKEN, (target / 'git-host-private/projects.json').read_text())
        self.call('drop', 'vm-08', alias=sent['alias'])
        self.assertEqual(json.loads(manifest.read_text())['projects'], {})
        self.assertFalse(folder.exists())

    def test_shared_vm_publication_survives_refresh_and_rejects_stale_preview(self) -> None:
        view = self.call('preview', **self.request)
        sent = self.call('share', **self.request, revision=view['revision'])
        self.sync()
        self.assertEqual(set(self.manifest()), {'p1', sent['alias']})
        self.call('share', ok=False, **self.request, revision=view['revision'])
        self.call('preview', ok=False, source='../vm-07', project='p1', branches=[])
        self.call('preview', ok=False, source=self.VM, project='p1', branches=['unavailable'])
        self.call('drop', ok=False, alias='p1')
        self.assertEqual(set(self.manifest()), {'p1', sent['alias']})
        self.settings('remove', 'p1')
        self.call('share', ok=False, **self.request, revision=view['revision'])

    def test_commits_between_agents_stay_local(self) -> None:
        view = self.call('preview', **self.request)
        sent = self.call('share', **self.request, revision=view['revision'])
        original = self.heads(self.alpha)
        url = test_chat_git.ChatGitTest.gateway(self) + '/' + sent['alias'] + '.git'
        guest = self.work / 'guest'
        self.git('clone', '--branch', 'read-01', url, str(guest))
        self.commit(guest, 'done.txt', 'committed')
        self.commit(guest, 'second.txt', 'second')
        self.commit(guest, 'CODEOWNERS', 'private metadata')
        (guest / 'pending.txt').write_text('not ready')
        self.git('-C', str(guest), 'add', 'pending.txt')
        (guest / 'done.txt').write_text('dirty')
        for ref in ('main', 'work', 'handoff/read-02'):
            refused = test_chat_git.ChatGitTest.at_guest(self, guest, 'push', 'origin', 'HEAD:' + ref)
            self.assertNotEqual(refused.returncode, 0)
        pushed = test_chat_git.ChatGitTest.at_guest(self, guest, 'push', 'origin', 'HEAD:handoff/read-01')
        self.assertEqual(pushed.returncode, 0, pushed.stderr)
        self.assertEqual(self.heads(self.alpha), original)
        request = {'project': sent['alias'], 'branches': ['handoff/read-01']}
        preview = self.call('preview', **request)
        target = self.call('share', **request, revision=preview['revision'])
        clone = self.guest_clone(target['alias'], 'read-01')
        self.assertEqual((clone / 'done.txt').read_text(), 'committed')
        self.assertFalse((clone / 'pending.txt').exists())
        self.assertEqual((clone / 'second.txt').read_text(), 'second')
        self.assertFalse((clone / 'CODEOWNERS').exists())
        self.assertEqual(self.git('-C', str(clone), 'rev-list', '--count', 'origin/main..HEAD').strip(), '3')
        self.assert_clean(self.served(target['alias']))
        log = self.git('-C', str(clone), 'log', '--all')
        self.assertNotIn('Guest Agent', log)
        self.assertNotIn('Правка агента', log)

    def test_denies_secret_even_in_intermediate_commit(self) -> None:
        view = self.call('preview', **self.request)
        sent = self.call('share', **self.request, revision=view['revision'])
        url = test_chat_git.ChatGitTest.gateway(self) + '/' + sent['alias'] + '.git'
        guest = self.work / 'guest'
        self.git('clone', url, str(guest))
        self.commit(guest, 'secret.txt', GITHUB_TOKEN)
        self.commit(guest, 'secret.txt', 'removed')
        result = test_chat_git.ChatGitTest.at_guest(self, guest, 'push', 'origin', 'HEAD:handoff/main')
        self.assertNotEqual(result.returncode, 0)
        self.assertNotIn(GITHUB_TOKEN, result.stderr)
        self.assertNotIn('refs/heads/handoff/main', self.heads(self.served(sent['alias'])))
