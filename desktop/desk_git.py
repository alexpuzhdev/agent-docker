"""Two local, synthetic Git fixtures. No adapter accepts a user repository.

Git is used ONLY inside newly created directories to build the teaching example.
Subsequent reads compare the two declared files with immutable fixture contents.
No Git commands, tests, directory scans or writes in a reopened worktree.
"""

from contextlib import ExitStack
from dataclasses import dataclass
import difflib
import hashlib
import json
import os
from pathlib import Path
import stat
import subprocess

from desk_model import File, Snapshot
from notebook import Invalid


@dataclass(frozen=True)
class Example:
    project: str
    name: str
    alias: str
    executor: str
    filename: str
    original: str
    proposed: str
    test: str
    checks: tuple[str, ...]

    @property
    def testname(self):
        return "test_" + self.filename


EXAMPLES = (
    Example("mayak", "Маяк", "pay-42", "Codex · VM 01", "invoice.py",
            'def total(items, discount):\n'
            '    subtotal = sum(items)\n'
            '    return subtotal - discount\n',
            'def total(items, discount):\n'
            '    """Сумма к оплате в копейках."""\n'
            '    subtotal = sum(items)\n'
            '    return max(0, subtotal - discount)\n',
            'from invoice import total\n\n\n'
            'def test_discount_exceeds_price():\n'
            '    assert total([250, 150], 500) == 0\n\n\n'
            'def test_regular_discount():\n'
            '    assert total([250, 150], 100) == 300\n',
            ("test_discount_exceeds_price", "test_regular_discount")),
    Example("orbita", "Орбита", "search-17", "Claude · VM 02", "search.py",
            'def normalize(query):\n'
            '    return query.lower()\n',
            'def normalize(query):\n'
            '    """Убираем лишние пробелы в поисковой строке."""\n'
            '    return " ".join(query.casefold().split())\n',
            'from search import normalize\n\n\n'
            'def test_spaces():\n'
            '    assert normalize("  Синий   КИТ ") == "синий кит"\n\n\n'
            'def test_empty():\n'
            '    assert normalize("  ") == ""\n',
            ("test_spaces", "test_empty")),
)


def seed(root: Path, example: Example) -> str:
    """Never reinitialize, clean up or reuse a pre-existing directory."""
    folder = root / example.project
    folder.mkdir(mode=0o700)
    owner = folder / "owner"
    owner.mkdir(mode=0o700)
    identity = {"NAME": "Atrice Demo", "EMAIL": "fixture@example.invalid",
                "DATE": "2026-01-01T00:00:00Z"}
    env = {"PATH": "/usr/bin:/bin", "GIT_CONFIG_NOSYSTEM": "1",
           "GIT_CONFIG_GLOBAL": "/dev/null", "GIT_ALLOW_PROTOCOL": "",
           **{f"GIT_{who}_{key}": val for who in ("AUTHOR", "COMMITTER")
              for key, val in identity.items()}}

    def git(*args):
        return subprocess.run(
            ["/usr/bin/git", "-c", "core.hooksPath=/dev/null", *args],
            cwd=owner, env=env, stdin=subprocess.DEVNULL, capture_output=True,
            check=True, timeout=5).stdout.decode("ascii").strip()

    try:
        # Only the two built-in strings in this new example enter the base commit.
        git("init", "--quiet", "--template=", "--initial-branch=main", "--object-format=sha1")
        (owner / ".gitignore").write_text("private.txt\n", encoding="utf-8")
        (owner / example.filename).write_text(example.original, encoding="utf-8")
        git("add", "--", ".gitignore", example.filename)
        git("commit", "--quiet", "-m", "Synthetic Desktop example")
        base = git("rev-parse", "HEAD")
        # A dirty owner checkout exists before constructing the task checkout.
        (owner / example.filename).write_text("# Правка владельца\n" + example.original,
                                              encoding="utf-8")
        (owner / "private.txt").write_text("ignored example\n", encoding="utf-8")
        (owner / "draft.txt").write_text("untracked owner draft\n", encoding="utf-8")
        task = folder / example.alias
        git("worktree", "add", "--quiet", "--detach", str(task), base)
        (task / example.filename).write_text(example.proposed, encoding="utf-8")
        (task / example.testname).write_text(example.test, encoding="utf-8")
        return base
    except subprocess.SubprocessError as exc:
        raise Invalid("Не удалось подготовить учебные деревья Git.") from exc


def _read(fd, name):
    handle = os.open(name, os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW, dir_fd=fd)
    with os.fdopen(handle, "rb") as src:
        info = os.fstat(handle)
        if (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1
                or info.st_uid != os.geteuid() or info.st_mode & 0o022):
            raise Invalid("Проверьте тип и права учебного файла.")
        raw = src.read(65537)
        if len(raw) > 65536 or raw.count(b"\n") > 512 or os.fstat(handle).st_ctime_ns != info.st_ctime_ns:
            raise Invalid("Слишком большой или изменяющийся учебный файл.")
        text = raw.decode("utf-8")
        if text and not text.replace("\n", " ").replace("\t", " ").isprintable():
            raise Invalid("Непечатный текст в учебном файле.")
        return text


def _file(name, before, after, untracked=False):
    lines = difflib.unified_diff(before.splitlines(True), after.splitlines(True),
                                 "/dev/null" if untracked else "a/" + name, "b/" + name)
    patch = "".join(line if line.endswith("\n") else line + "\n\\ No newline at end of file\n"
                    for line in lines)
    return File(name, after, patch, untracked)


def snapshot(root_fd: int, example: Example, base: str) -> Snapshot:
    with ExitStack() as stack:
        fd = root_fd
        for part in (example.project, example.alias):
            fd = os.open(part, os.O_DIRECTORY | os.O_RDONLY | os.O_NOFOLLOW, dir_fd=fd)
            stack.callback(os.close, fd)
            info = os.fstat(fd)
            if info.st_uid != os.geteuid() or info.st_mode & 0o022:
                raise Invalid("Проверьте владельца учебного дерева.")
        files = (_file(example.filename, example.original, _read(fd, example.filename)),
                 _file(example.testname, "", _read(fd, example.testname), untracked=True))
    raw = json.dumps([example.project, example.alias, base, [(f.name, f.content) for f in files]],
                     ensure_ascii=False, separators=(",", ":")).encode()
    return Snapshot(hashlib.sha256(raw).hexdigest(), files)
