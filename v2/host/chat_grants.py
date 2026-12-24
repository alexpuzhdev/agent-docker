import hashlib
import json
import re
from typing import Any


class ChatGrants:
    CONVERSATION = re.compile(r'[0-9a-f]{8}-(?:[0-9a-f]{4}-){3}[0-9a-f]{12}')
    PROJECT = re.compile(r'repo-[0-9]{2,9}')

    @classmethod
    def initial(cls, conversation: str, instance: str) -> dict[str, Any]:
        if not cls.CONVERSATION.fullmatch(conversation) or not instance:
            raise ValueError('Не удалось установить владельца ВМ.')
        return {'owner': conversation, 'instance': instance, 'serial': 0, 'grants': {}}

    @staticmethod
    def digest(value: object) -> str:
        return hashlib.sha256(json.dumps(value, sort_keys=True).encode()).hexdigest()

    @staticmethod
    def specs(request: dict[str, Any], name: str) -> list[str]:
        values = request.get(name, [])
        if not isinstance(values, list) or not all(isinstance(item, str) for item in values):
            raise ValueError('Ожидался список веток.')
        return sorted(values)

    @classmethod
    def grant(cls, request: dict[str, Any], profile: dict[str, Any], fingerprint: str,
              serial: int, previous: dict[str, Any]) -> dict[str, Any]:
        reads, writes = cls.specs(request, 'read'), cls.specs(request, 'write')
        base = profile.get('baseBranch')
        branches = [base, *reads, *writes]
        task = request.get('task', '')
        conflicts = (
            (not base, 'Укажите конкретную базовую ветку в настройках Git.'),
            (len(branches) > 65 or len(set(branches)) != len(branches), 'Укажите не более 64 разных веток без базы.'),
            (task and task not in writes, 'Для worktree выберите одну из веток записи.'),
        )
        for invalid, problem in conflicts:
            if invalid:
                raise ValueError(problem)
        requested = {'profile': fingerprint, 'read': reads, 'write': writes, 'task': task}
        if all(previous.get(key) == value for key, value in requested.items()):
            return previous
        aliases = {base: 'main'}
        aliases.update({branch: f'read-{i:02}' for i, branch in enumerate(reads, 1)})
        aliases.update({branch: f'work-{i:02}' for i, branch in enumerate(writes, 1)})
        return {**requested, 'alias': f'repo-{serial:02}', 'refs': aliases}

    @staticmethod
    def settings(profile: dict[str, Any], grant: dict[str, Any]) -> dict[str, Any]:
        settings = {key: value for key, value in profile.items()
                    if key not in ('branchRules', 'readBranches', 'workspace', 'taskBranch')}
        return {**settings, 'writeBranch': '', 'write': bool(grant['write']),
                'branchRules': {'read': grant['read'], 'write': grant['write']},
                'chatRefs': grant['refs'], 'chatAlias': grant['alias'], 'chatTask': grant['task']}

    @staticmethod
    def access(settings: dict[str, Any]) -> dict[str, Any]:
        names = settings['chatRefs']
        rules = settings['branchRules']
        return {'read': [names[name] for name in rules['read']],
                'write': [names[name] for name in rules['write']],
                'base': 'main', 'workspace': '', 'taskBranch': names.get(settings['chatTask'], '')}
