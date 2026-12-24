import hashlib
import json
import shutil
import sys
import tempfile
import time
import unittest
from pathlib import Path
from typing import Any
from uuid import uuid4

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from taskd.guest import ChannelLost
from taskd.stand import StandGuest


@unittest.skipUnless(shutil.which('tmux'), 'требуется tmux')
class DialogTest(unittest.TestCase):
    def setUp(self) -> None:
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.guest = StandGuest(self.root)
        self.addCleanup(self.guest.close)
        self.dialog = str(uuid4())
        self.turn = uuid4().hex
        agent = self.guest.bin / 'claude'
        agent.write_text(f'#!{sys.executable}\n' + """
import json, sys, time
from pathlib import Path
event = json.loads(input())
text = event['message']['content']
with Path('received').open('a') as log:
    print(sys.argv[-2], sys.argv[-1], text, file=log)
if text == 'stream':
    assert '--include-partial-messages' in sys.argv
    print(json.dumps({'type':'stream_event','event':{'type':'content_block_delta',
        'delta':{'type':'text_delta','text':'Начало'}}}), flush=True)
    time.sleep(1.5)
    text = 'Начало и конец'
if text == 'wait':
    time.sleep(120)
if text == 'permission':
    print(json.dumps({'type':'control_request','request_id':'same','request':{
        'subtype':'can_use_tool','tool_name':'Read','input':{'file_path':'fixture'}}}), flush=True)
    text = json.loads(input())['response']['response']['behavior']
print(json.dumps({'type':'result','subtype':'success','session_id':sys.argv[-1],'result':text}), flush=True)
""")

    def request(self, action: str, prompt: str = '', **params: Any) -> dict[str, Any]:
        operation = 'git-isolation' if action in ('git-initial', 'git-check') else 'chat'
        message = dict(op=operation, action=action, conversation=self.dialog, turn=self.turn,
                       cwd=str(self.guest.project), not_after=time.time() + 12, **params)
        data = prompt.encode()
        if data:
            message.update(assignment_bytes=len(data), assignment_sha256=hashlib.sha256(data).hexdigest())
        reply, payload = self.guest.protocol.request(message, data or None)
        return json.loads(payload) if reply.get('ok') else reply

    def wait(self, state: str) -> dict[str, Any]:
        deadline = time.monotonic() + 8
        while time.monotonic() < deadline:
            reply = self.request('status')
            if reply.get('state') != 'running':
                self.assertEqual(reply.get('state'), state, reply)
                return reply
            time.sleep(0.08)
        self.fail('нет ответа')

    def history(self) -> None:
        directory = self.guest.claude_dir / 'projects' / self.guest.responder.project_folder(str(self.guest.project))
        directory.mkdir(parents=True)
        records = [
            {'sessionId': owner, 'cwd': str(self.guest.project), 'type': 'user',
             'message': {'role': 'user', 'content': text}}
            for owner, text in [(self.dialog, 'история'), (str(uuid4()), 'чужой текст')]
        ]
        (directory / (self.dialog + '.jsonl')).write_text(''.join(json.dumps(item) + '\n' for item in records))

    def test_git_isolation_refuses_existing_clone_and_foreign_history(self) -> None:
        self.assertEqual(self.request('git-initial'), {'state': 'isolated'})
        (self.guest.home / '.git').mkdir()
        self.assertFalse(self.request('git-initial')['ok'])
        self.assertEqual(self.request('git-check'), {'state': 'isolated'})
        self.history()
        self.dialog = str(uuid4())
        self.assertFalse(self.request('git-check')['ok'])

    def test_stream_is_visible_before_final_result(self) -> None:
        self.request('new', 'stream')
        deadline = time.monotonic() + 4
        while time.monotonic() < deadline:
            reply = self.request('status')
            if reply.get('text'):
                self.assertEqual(reply, {'state': 'running', 'text': 'Начало'})
                break
            time.sleep(0.05)
        else:
            self.fail('нет промежуточного текста')
        self.assertEqual(self.wait('done')['text'], 'Начало и конец')

    def test_create_resume_and_recover_lost_reply(self) -> None:
        self.guest.drop_reply = 1
        with self.assertRaises(ChannelLost):
            self.request('new', 'привет')
        self.assertIn(self.request('new', 'привет').get('state'), ('running', 'done'))
        self.assertEqual(self.wait('done')['text'], 'привет')
        self.assertFalse(self.request('new', 'замена')['ok'])
        self.history()
        self.turn = uuid4().hex
        self.request('resume', 'второе')
        self.assertEqual(self.wait('done')['text'], 'второе')
        self.assertEqual((self.guest.project / 'received').read_text().splitlines(),
                         [f'--session-id {self.dialog} привет', f'--resume {self.dialog} второе'])

    def test_permission_and_interrupt(self) -> None:
        for answer in ('deny', 'allow'):
            self.turn = uuid4().hex
            self.dialog = str(uuid4())
            self.request('new', 'permission')
            question = self.wait('permission')
            self.assertIn('fixture', question['text'])
            self.assertFalse(self.request(answer, ticket='stale')['ok'])
            self.request(answer, ticket=question['ticket'])
            self.assertEqual(self.wait('done')['text'], answer)
        self.turn = uuid4().hex
        self.dialog = str(uuid4())
        self.request('new', 'wait')
        self.request('cancel')
        self.wait('cancelled')

    def test_live_and_missing_directory_still_show_history(self) -> None:
        self.history()
        self.guest.tmux('new-session', '-d', '-s', 'resume-' + self.dialog, 'sleep', '30')
        self.assertFalse(self.request('resume', 'нельзя')['ok'])
        self.assertFalse((self.guest.project / 'received').exists())
        self.guest.project.rmdir()
        reply = self.request('history')
        self.assertIn('история', str(reply))
        self.assertNotIn('чужой текст', str(reply))
        self.assertTrue(reply['reason'])

    def test_history_crosses_large_metadata_and_split_lines(self) -> None:
        self.history()
        transcript = next((self.guest.claude_dir / 'projects').rglob('*.jsonl'))
        with transcript.open('a') as source:
            source.write(json.dumps({'type': 'progress', 'data': 'x' * 650000}) + '\n')
            source.write(json.dumps({'sessionId': self.dialog, 'cwd': str(self.guest.project),
                                     'type': 'assistant', 'message': {'content': 'ответ'}}) + '\n')
            source.write(json.dumps({'type': 'progress', 'data': 'y' * 524250}) + '\n')
        self.assertEqual(self.request('history')['messages'], [
            {'role': 'user', 'text': 'история'}, {'role': 'assistant', 'text': 'ответ'}])

    def test_long_project_key_still_reads_history(self) -> None:
        self.history()
        shortened = self.guest.claude_dir / 'projects' / 'shortened'
        directory = shortened.parent / self.guest.responder.project_folder(str(self.guest.project))
        directory.rename(shortened)
        reply = self.request('history')
        self.assertIn('история', str(reply))
        self.assertNotIn('чужой текст', str(reply))

    def test_permission_late_reply_and_parallel_submit(self) -> None:
        self.request('new', 'permission')
        question = self.wait('permission')
        turn = self.turn
        self.turn = uuid4().hex
        self.assertFalse(self.request('new', 'второй ход')['ok'])
        self.turn = turn
        self.request('deny', ticket=question['ticket'])
        self.assertFalse(self.request('allow', ticket=question['ticket'])['ok'])
        self.assertEqual(self.wait('done')['text'], 'deny')
        self.assertEqual(len((self.guest.project / 'received').read_text().splitlines()), 1)
