"""Подставной claude для стенда: ведёт себя как рабочий в управляемой сессии.

Запускается гостевой службой стенда вместо настоящего Claude (через PATH
сервера tmux стенда) теми же аргументами: --session-id, --name, --settings и
позиционная ссылка на поручение. Повторяет то, что проверил taskd.claude_probe
на Claude Code 2.1.326:

  * хуки из файла --settings вызываются как у Claude: SessionStart,
    UserPromptSubmit (с prompt), Stop, Notification (agent_needs_input),
    SessionEnd — JSON на stdin команды;
  * позиционный промпт сразу начинает ход; вставка (bracketed paste) и Enter
    начинают следующий;
  * Escape во время хода его прерывает, и Stop после этого не приходит;
  * пока жив, держит запись о себе в реестре (ATRICE_STAND_REGISTRY/<pid>.json:
    sessionId, pid, procStart — как sessions/ в CLAUDE_CONFIG_DIR у Claude
    Code 2.1.326); по ней гость подтверждает владельца панели.

Поведение по меткам в тексте задачи (только для стенда):
  [stand:slow=N]   ход длится N секунд (прерывается Escape);
  [stand:ask]      рабочий просит разрешение (Notification) и ждёт Enter;
  [stand:bad-report] отчёт с чужим маркером;
  [stand:no-report]  ход заканчивается без отчёта;
  [stand:exit]     агент завершается посреди хода (сессия закрывается).
"""

import json
import os
import re
import select
import subprocess
import sys
import termios
import time
import tty

TASK = re.compile(r'tsk_[0-9A-HJKMNP-TV-Z]{26}')
FOLDER = re.compile(r'Прочитай (\S+)/assignment\.md')
NONCE = re.compile(r'nonce — ровно "([0-9a-f]{32})"')
FLAGS = ('--session-id', '--name', '--settings', '--print', '--model', '--resume')


class Interrupted(Exception):
    pass


class StandClaude:
    def __init__(self, argv):
        self.session_id = ''
        self.settings = {}
        self.prompt = None
        for argument in argv:
            if argument.startswith('--session-id='):
                self.session_id = argument.split('=', 1)[1]
            elif argument.startswith('--settings='):
                with open(argument.split('=', 1)[1], encoding='utf-8') as handle:
                    self.settings = json.load(handle)
            elif not argument.startswith('--'):
                self.prompt = argument
        self.pending = b''

    def hook(self, event, **fields):
        payload = dict(fields, hook_event_name=event, session_id=self.session_id, cwd=os.getcwd(),
                       transcript_path='/dev/null')
        for group in (self.settings.get('hooks') or {}).get(event, []):
            for command in group.get('hooks', []):
                subprocess.run(command['command'], shell=True, input=json.dumps(payload).encode(),
                               stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=10)

    def say(self, text):
        sys.stdout.write(text + '\r\n')
        sys.stdout.flush()

    def keys(self, timeout):
        """Байты с терминала за timeout; Escape во время хода — Interrupted."""
        if not select.select([0], [], [], timeout)[0]:
            return b''
        data = os.read(0, 4096)
        if not data:
            raise SystemExit(0)
        return data

    def wait(self, seconds, interruptible=True):
        deadline = time.monotonic() + seconds
        while time.monotonic() < deadline:
            data = self.keys(min(0.1, max(deadline - time.monotonic(), 0)))
            if interruptible and data == b'\x1b':
                raise Interrupted()

    def work(self, prompt):
        self.hook('UserPromptSubmit', prompt=prompt, permission_mode='default')
        task = TASK.search(prompt)
        folder = FOLDER.search(prompt)
        if not task or not folder:
            self.say('Модель: не поручение, отвечаю коротко.')
            self.hook('Stop', stop_hook_active=False)
            return
        task_id, folder = task.group(0), folder.group(1)
        with open(os.path.join(folder, 'assignment.md'), encoding='utf-8') as handle:
            assignment = handle.read()
        nonce = NONCE.search(assignment).group(1)
        body = assignment.split('## Задача', 1)[-1].split('## Как сдать отчёт', 1)[0].strip()
        self.say('Модель: работаю над %s' % task_id)
        slow = re.search(r'\[stand:slow=(\d+(?:\.\d+)?)\]', body)
        try:
            self.wait(float(slow.group(1)) if slow else 0.3)
            if '[stand:exit]' in body:
                raise SystemExit(3)
            if '[stand:ask]' in body:
                self.hook('Notification', notification_type='agent_needs_input', message='Claude needs your permission')
                self.say('Do you want to proceed? 1. Yes  2. No')
                while True:
                    data = self.keys(0.1)
                    if data == b'\x1b':
                        raise Interrupted()
                    if b'\r' in data or b'\n' in data:
                        break
        except Interrupted:
            self.say('Interrupted · What should Claude do instead?')
            return
        if '[stand:no-report]' not in body:
            report = {'task_id': task_id, 'nonce': nonce if '[stand:bad-report]' not in body else '0' * 32,
                      'outcome': 'done',
                      'summary': 'Стенд: выполнено %s. Задача: %s' % (task_id, body[:200]),
                      'findings': [{'severity': 'medium', 'title': 'Замечание стенда к %s' % task_id,
                                    'file': 'cli/orchestratorcheck.go', 'line': 1,
                                    'detail': 'Найдено подставным рабочим.'}],
                      'links': [{'kind': 'file', 'ref': 'reports/%s.md' % task_id}]}
            temporary = os.path.join(folder, 'report.json.tmp')
            with open(temporary, 'w', encoding='utf-8') as handle:
                json.dump(report, handle, ensure_ascii=False)
            os.rename(temporary, os.path.join(folder, 'report.json'))
        self.say('Модель: готово, отчёт сдан.')
        self.hook('Stop', stop_hook_active=False)

    def register(self):
        folder = os.environ.get('ATRICE_STAND_REGISTRY')
        if not folder or not self.session_id:
            return None
        with open('/proc/self/stat', 'rb') as handle:
            started = handle.read().rsplit(b')', 1)[1].split()[19].decode()
        path = os.path.join(folder, '%d.json' % os.getpid())
        with open(path + '.tmp', 'w', encoding='utf-8') as handle:
            json.dump({'pid': os.getpid(), 'sessionId': self.session_id, 'procStart': started,
                       'cwd': os.getcwd(), 'kind': 'interactive'}, handle)
        os.rename(path + '.tmp', path)
        return path

    def run(self):
        self.hook('SessionStart', source='startup')
        if self.prompt:
            self.work(self.prompt)
        line = b''
        while True:
            data = self.keys(1.0)
            if not data:
                continue
            data = data.replace(b'\x1b[200~', b'').replace(b'\x1b[201~', b'')
            if data == b'\x1b':
                continue
            for byte in data:
                if byte in (13, 10):
                    if line.strip():
                        self.work(line.decode('utf-8', 'replace').strip())
                    line = b''
                else:
                    line += bytes([byte])


class StandWorkerCommand:
    """Запуск подставного claude: --help или сессия с хуками."""

    @staticmethod
    def run(argv):
        if '--help' in argv:
            print('Usage: claude [options] [prompt]\n' + '\n'.join('  %s <value>' % flag for flag in FLAGS))
            return 0
        claude = StandClaude(argv)
        record = claude.register()
        attributes = None
        if os.isatty(0):
            attributes = termios.tcgetattr(0)
            tty.setcbreak(0)
        try:
            claude.run()
        except SystemExit as leaving:
            return leaving.code or 0
        finally:
            if attributes is not None:
                termios.tcsetattr(0, termios.TCSADRAIN, attributes)
            claude.hook('SessionEnd', reason='exit')
            if record:
                try:
                    os.unlink(record)
                except OSError:
                    pass
        return 0


if __name__ == '__main__':
    sys.exit(StandWorkerCommand.run(sys.argv[1:]))
