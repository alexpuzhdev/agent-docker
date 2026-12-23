#!/usr/bin/env python3

import argparse
import http.client
import json
import os
import re
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Protocol


@dataclass(frozen=True)
class GuestProject:
    alias: str
    base: str
    read: list[str]
    write: list[str]
    workspace: str
    task_branch: str
    push: bool

    NAME = re.compile(r'[a-z](?:[a-z0-9-]{0,30}[a-z0-9])?')
    BRANCH = re.compile(r'[A-Za-z0-9][A-Za-z0-9_.-]*(?:/[A-Za-z0-9][A-Za-z0-9_.-]*)*')

    def __post_init__(self) -> None:
        if not self.NAME.fullmatch(self.alias) or (self.workspace and not self.NAME.fullmatch(self.workspace)):
            raise ValueError
        names = [self.base, *(item.removesuffix('/*') for item in self.read + self.write)]
        if any(not self.BRANCH.fullmatch(name) or '..' in name or len(name) > 120 for name in names):
            raise ValueError
        if self.task_branch:
            self.check_branch(self.task_branch)

    def check_branch(self, branch: str) -> None:
        allowed = any(branch.startswith(rule[:-1]) if rule.endswith('/*') else rule == branch for rule in self.write)
        if not allowed or not self.BRANCH.fullmatch(branch) or '..' in branch or len(branch) > 120:
            raise ValueError(f'{self.alias}: ветка задачи вне разрешённых правил записи.')

    def visible(self) -> list[str]:
        return list(dict.fromkeys([self.base, *self.read, *self.write]))

    def describe(self) -> str:
        status = 'доступен' if self.push else 'закрыт'
        return (f'{self.alias}  база {self.base}  видны {", ".join(self.visible())}  '
                f'запись {", ".join(self.write) or "-"}  push {status}  '
                f'папка {self.workspace or "-"}  задача {self.task_branch or "-"}')


class Catalog(Protocol):
    HOST: str

    def catalog(self) -> list[GuestProject]: ...


class Git(Protocol):
    def __call__(self, directory: Path, *args: str) -> str: ...


class Gateway(Catalog):
    HOST = 'git.agent-docker.test'
    LIMIT = 512 * 1024

    @classmethod
    def catalog(cls) -> list[GuestProject]:
        connection = http.client.HTTPConnection(cls.HOST, timeout=5)
        try:
            connection.request('GET', '/atrice/capabilities')
            response = connection.getresponse()
            if response.status != 200:
                raise ValueError('Каталог недоступен. Проверьте подключение и версию Git-шлюза.')
            payload = response.read(cls.LIMIT + 1)
        finally:
            connection.close()
        if len(payload) > cls.LIMIT:
            raise ValueError
        report = json.loads(payload)
        if report['version'] != 1 or len(report['projects']) > 16:
            raise ValueError
        return [GuestProject(task_branch=item.pop('taskBranch'), **item) for item in report['projects']]


class LocalGit(Git):
    def __call__(self, directory: Path, *args: str) -> str:
        env = {key: value for key, value in os.environ.items() if not key.startswith('GIT_')}
        env.update(GIT_TERMINAL_PROMPT='0', GIT_ALLOW_PROTOCOL='http', GIT_CONFIG_NOSYSTEM='1',
                   GIT_CONFIG_GLOBAL=os.devnull)
        result = subprocess.run(['git', '-c', 'core.hooksPath=/dev/null', '-c', 'http.followRedirects=false',
                                 '-c', 'http.proxy=', *args], cwd=directory, env=env, check=True,
                                stdout=subprocess.PIPE, text=True)
        return result.stdout.strip()


@dataclass
class Workspace:
    gateway: Catalog
    git: Git

    @staticmethod
    def folder(*parts: str) -> Path:
        root = Path.home()
        for part in parts:
            root /= part
            if root.is_symlink():
                raise ValueError(f'Папка {root} является ссылкой.')
            root.mkdir(mode=0o700, exist_ok=True)
        return root

    def checkout(self, project: GuestProject, task: str) -> Path:
        parents = [project.workspace] if project.workspace else []
        root = self.folder('projects', *parents)
        repo = root / project.alias
        url = f'http://{self.gateway.HOST}/{project.alias}.git'
        if repo.is_symlink() or (repo.exists() and not (repo / '.git').is_dir()):
            raise ValueError(f'Путь занят: {repo}')
        if not repo.exists():
            self.git(root, 'clone', '--no-tags', '--branch', project.base, url, project.alias)
        else:
            if (repo / '.git').is_symlink() or self.git(repo, 'remote', 'get-url', 'origin') != url:
                raise ValueError(f'Проверьте origin и каталог .git в {repo}.')
            self.git(repo, 'fetch', '--no-tags', '--prune', 'origin')
        if not task:
            return repo
        parent = self.folder('tasks', *parents, task.replace('/', '+'))
        target = parent / project.alias
        self.worktree(repo, target, task, project.base)
        return target

    def worktree(self, repo: Path, target: Path, task: str, base: str) -> None:
        if target.is_symlink():
            raise ValueError(f'Путь занят: {target}')
        if target.exists():
            common = self.git(target, 'rev-parse', '--path-format=absolute', '--git-common-dir')
            if (Path(common) != repo / '.git' or self.git(target, 'branch', '--show-current') != task
                    or self.git(target, 'rev-parse', '--show-toplevel') != str(target)):
                raise ValueError(f'Путь занят: {target}')
            return
        local = f'refs/heads/{task}'
        remote = f'refs/remotes/origin/{task}'
        refs = self.git(repo, 'for-each-ref', '--format=%(refname)', local, remote).splitlines()
        if local in refs:
            self.git(repo, 'worktree', 'add', str(target), task)
            return
        start = remote if remote in refs else f'refs/remotes/origin/{base}'
        self.git(repo, 'worktree', 'add', '--no-track', '-b', task, str(target), start)

    def run(self) -> None:
        parser = argparse.ArgumentParser(prog='atrice')
        commands = parser.add_subparsers(dest='command', required=True)
        capabilities = commands.add_parser(
            'capabilities', help='права на ветки и готовность публикации',
            description='Для чтения видны ветки из base, read и write, включая ветки записи при push=false. '
                        'Правило задаёт точное имя или префикс, например feat/*. '
                        'Для отправки нужны совпадение с write и push=true. Окончательное решение принимает хост.',
        )
        capabilities.add_argument('--json', action='store_true', help='JSON с общим списком правил видимости visible')
        prepare = commands.add_parser('workspace')
        prepare.add_argument('aliases', nargs='*', help='алиасы проектов, по умолчанию все')
        prepare.add_argument('--task', help='ветка задачи вместо настроенной в меню')
        args = parser.parse_args()
        projects = self.gateway.catalog()
        if args.command == 'capabilities':
            rows = [dict(vars(p), visible=p.visible()) for p in projects]
            for row in rows:
                row['taskBranch'] = row.pop('task_branch')
            print(json.dumps({'version': 1, 'projects': rows}) if args.json else
                  '\n'.join(project.describe() for project in projects) or 'Нет опубликованных проектов.')
            return
        selected = [p for p in projects if not args.aliases or p.alias in args.aliases]
        if not selected or set(args.aliases) - {p.alias for p in selected}:
            raise ValueError('Проект не опубликован. Проверьте atrice capabilities.')
        if args.task is not None:
            for project in selected:
                project.check_branch(args.task)
        for project in selected:
            print(self.checkout(project, args.task or project.task_branch))


if __name__ == '__main__':
    try:
        Workspace(Gateway(), LocalGit()).run()
    except ValueError as error:
        sys.exit(str(error) or 'Некорректный ответ Git-шлюза.')
    except (OSError, KeyError, TypeError, AttributeError, http.client.HTTPException, subprocess.CalledProcessError):
        sys.exit('Не удалось подготовить рабочую папку или получить доступ к Git-шлюзу.')
