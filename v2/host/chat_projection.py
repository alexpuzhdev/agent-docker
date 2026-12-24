import json
import os
import re
import subprocess
import sys
from pathlib import Path


class PublicRefs:
    def __init__(self, path: Path) -> None:
        self.path = path

    def git(self, *args: str, data: str = '') -> str:
        env = {'PATH': os.environ['PATH'], 'GIT_CONFIG_GLOBAL': os.devnull, 'GIT_CONFIG_NOSYSTEM': '1'}
        return subprocess.run(['git', '-C', str(self.path), *args], env=env, input=data, text=True,
                              capture_output=True, timeout=30, check=True).stdout

    def apply(self, names: dict[str, str], optional: list[str], base: str) -> None:
        refs = self.git('for-each-ref', '--format=%(refname) %(objectname)').splitlines()
        heads = {ref.removeprefix('refs/heads/'): oid for ref, oid in (item.split() for item in refs)}
        if (names[base] != 'main' or base not in heads or len(set(names.values())) != len(names)
                or not set(heads) <= names.keys() or not names.keys() - heads.keys() <= set(optional)):
            raise ValueError
        if not all(re.fullmatch(r'main|(?:read|work)-[0-9]{2}', alias) for alias in names.values()):
            raise ValueError
        self.git('update-ref', '--stdin', data=''.join(f'delete refs/heads/{name}\n' for name in heads))
        updates = ''.join(f'create refs/heads/{names[name]} {oid}\n' for name, oid in heads.items())
        self.git('update-ref', '--stdin', data=updates)
        self.git('symbolic-ref', 'HEAD', 'refs/heads/main')


if __name__ == '__main__':
    try:
        config = json.loads(Path(sys.argv[1]).read_text())
        PublicRefs(Path(sys.argv[2])).apply(config['chatRefs'], config['branchRules']['write'], config['baseBranch'])
    except (ValueError, KeyError, TypeError, OSError, subprocess.SubprocessError):
        sys.exit('Не удалось собрать нейтральную проекцию веток.')
