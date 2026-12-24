import json
import os
import re
import resource
import shutil
import socket
import subprocess
import sys
import tempfile


class PushHook:
    MAX_BYTES = 256 * 1024 * 1024
    MESSAGES = {
        b'queued\n': 'Дифф передан владельцу в /git. После подтверждения выполните git fetch.',
        b'work\n': 'Запись разрешена только в ветку work.',
        b'branch\n': 'Запись в эту ветку запрещена правилами проекта.',
        b'partial\n': ('Изменения записаны в upstream, но новая копия на хосте не опубликована. '
                       'Проект открыт только для чтения до синхронизации хоста. Затем выполните '
                       'git fetch. Повторять push не нужно.'),
    }

    @classmethod
    def limit_pack(cls) -> None:
        resource.setrlimit(resource.RLIMIT_FSIZE, (cls.MAX_BYTES, cls.MAX_BYTES))

    @staticmethod
    def update(project: str | None) -> tuple[str, str, str]:
        data = sys.stdin.read(1025)
        updates = [line.split() for line in data.splitlines() if line.strip()]
        if len(data) > 1024 or len(updates) != 1 or len(updates[0]) != 3:
            raise ValueError('За один push можно обновить одну ветку.')
        old, new, target = updates[0]
        if not project and target != 'refs/heads/work':
            raise ValueError('Запись разрешена только в ветку work.')
        return old, new, target

    @classmethod
    def run(cls) -> None:
        project = os.environ.get('AT_PUBLISH_PROJECT')
        old, new, target = cls.update(project)
        if not re.fullmatch(r'refs/heads/([a-zA-Z0-9][a-zA-Z0-9_./-]{0,119})', target):
            raise ValueError('Запись разрешена только в ветки проекта.')
        if not all(re.fullmatch(r'[a-f0-9]{40}', oid) for oid in (old, new)) or not int(new, 16):
            raise ValueError('Удаление веток не разрешено.')
        excluded = f'^{old}\n'.encode()
        if not int(old, 16):
            if not project:
                raise ValueError('Создание веток не разрешено.')
            excluded = subprocess.check_output(['git', 'for-each-ref', '--format=^%(objectname)', 'refs/heads/'],
                                               stderr=subprocess.DEVNULL, timeout=30)
        with tempfile.TemporaryFile(dir=os.environ['TMPDIR']) as pack:
            result = subprocess.run(
                ['git', 'pack-objects', '--stdout', '--revs'],
                input=f'{new}\n'.encode() + excluded, stdout=pack, stderr=subprocess.DEVNULL, timeout=90,
                preexec_fn=cls.limit_pack,
            )
            size = pack.tell()
            if result.returncode or not 0 < size <= cls.MAX_BYTES:
                raise ValueError('Публикация содержит слишком большой или некорректный пакет Git.')
            pack.seek(0)
            request = {'generation': os.environ['AT_PUBLISHED_VIEW'], 'old': old, 'new': new, 'size': size}
            if project:
                request['project'] = project
                request['branch'] = target.removeprefix('refs/heads/')
            with socket.socket(socket.AF_UNIX) as client:
                client.settimeout(550)
                client.connect(os.environ['AT_PUBLISH_SOCKET'])
                with client.makefile('wb') as stream:
                    stream.write(json.dumps(request).encode() + b'\n')
                    shutil.copyfileobj(pack, stream, 65536)
                client.shutdown(socket.SHUT_WR)
                with client.makefile('rb') as acknowledgement:
                    reply = acknowledgement.readline(8)
            if reply != b'ok\n':
                raise ValueError(cls.MESSAGES.get(reply, 'Хост не подтвердил публикацию. '
                                                        'Проверьте состояние ветки и повторите push.'))


if __name__ == '__main__':
    try:
        PushHook.run()
    except ValueError as error:
        print(f'agent-docker: {error}', file=sys.stderr)
        sys.exit(1)
    except (OSError, subprocess.SubprocessError, KeyError):
        print('agent-docker: Публикация на хосте недоступна.', file=sys.stderr)
        sys.exit(1)
