"""Private, local Atrice drafts. No guest or Bot data is imported here."""

import copy
import fcntl
import json
import os
from pathlib import Path
import secrets
import stat
from datetime import datetime

MAX_FILE = 8 * 1024 * 1024
MAX_TEXT = 16 * 1024


class Invalid(ValueError):
    pass


def check_text(value):
    if (not isinstance(value, str) or len(value.encode()) > MAX_TEXT
            or (value and not value.replace("\n", " ").isprintable())):
        raise Invalid("До 16 КиБ печатного текста. Уберите табуляцию и скрытые символы.")


def title(value):
    if (not isinstance(value, str) or not 1 <= len(value) <= 60
            or not value.isprintable() or value != value.strip()):
        raise Invalid("Введите название от 1 до 60 символов без скрытых знаков.")
    return value


def unique(pairs):
    result = dict(pairs)
    if len(result) != len(pairs):
        raise Invalid("Повторяющиеся поля в локальном архиве.")
    return result


def validate(book):
    def require(ok):
        if not ok:
            raise Invalid("Проверьте формат локального архива Atrice.")

    def group(items, index, empty=False):
        require(isinstance(items, list) and type(index) is int)
        require(0 <= index < len(items) or (empty and not items and index == -1))
        names = set()
        for row in items:
            name = title(row["name"]).casefold()
            require(name not in names)
            names.add(name)
            yield row

    require(set(book) == {"schema", "active", "projects"} and type(book["schema"]) is int
            and book["schema"] == 1)
    for project in group(book["projects"], book["active"], True):
        require(set(project) == {"name", "active", "dialogs"})
        for dialog in group(project["dialogs"], project["active"]):
            require(set(dialog) == {"name", "draft", "entries"})
            check_text(dialog["draft"])
            require(isinstance(dialog["entries"], list))
            for row in dialog["entries"]:
                require(set(row) == {"at", "text"})
                datetime.strptime(row["at"], "%d.%m.%Y  %H:%M")
                check_text(row["text"])
                require(row["text"].strip())


class PrivateArchive:
    """One writer per private data directory. Subclasses own the file and schema."""

    def __init__(self, path, filename, validate, empty):
        self.filename, self.validate, self.empty = filename, validate, empty
        if not path.is_absolute():
            raise Invalid("Нужен абсолютный путь к данным.")
        path.mkdir(mode=0o700, parents=True, exist_ok=True)
        self.fd = os.open(path, os.O_DIRECTORY | os.O_RDONLY | os.O_NOFOLLOW)
        try:
            self._private(os.fstat(self.fd))
            fcntl.flock(self.fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            self.stamp = self._stamp()
            self.book = self._load()
        except Exception:
            self.close()
            raise

    @staticmethod
    def _private(info):
        if info.st_uid != os.geteuid() or info.st_mode & 0o077:
            raise Invalid("Нужны закрытые локальные данные владельца.")

    def _stamp(self):
        try:
            info = os.stat(self.filename, dir_fd=self.fd, follow_symlinks=False)
        except FileNotFoundError:
            return None
        self._private(info)
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_size > MAX_FILE:
            raise Invalid("Архив недоступен.")
        return info.st_dev, info.st_ino, info.st_ctime_ns

    def _load(self):
        if self.stamp is None:
            return self.empty()
        fd = os.open(self.filename, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=self.fd)
        with os.fdopen(fd, "rb") as src:
            info = os.fstat(fd)
            if (info.st_dev, info.st_ino, info.st_ctime_ns) != self.stamp:
                raise Invalid("Архив изменился.")
            data = json.loads(src.read(MAX_FILE + 1).decode(), object_pairs_hook=unique)
        self.validate(data)
        return data

    def _write(self, data):
        self.validate(data)
        raw = json.dumps(data, ensure_ascii=False, separators=(",", ":")).encode()
        if len(raw) > MAX_FILE:
            raise Invalid("Архив достиг 8 МиБ. Сократите текст или удалите ненужные диалоги.")
        name = ".new-" + secrets.token_hex(12)
        fd = os.open(name, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600, dir_fd=self.fd)
        try:
            with os.fdopen(fd, "wb") as dst:
                dst.write(raw)
                dst.flush()
                os.fsync(fd)
            if self.stamp != self._stamp():
                raise Invalid("Архив изменён вне приложения. Откройте Atrice заново.")
            os.replace(name, self.filename, src_dir_fd=self.fd, dst_dir_fd=self.fd)
        except Exception:
            os.unlink(name, dir_fd=self.fd)
            raise
        self.book = data
        self.stamp = self._stamp()
        os.fsync(self.fd)

    def close(self):
        os.close(self.fd)


class Store(PrivateArchive):
    def __init__(self, path=None):
        if path is None:
            path = Path(os.getenv("XDG_DATA_HOME") or Path.home() / ".local/share") / "atrice-desktop"
        super().__init__(path, "projects.json", validate,
                         lambda: {"schema": 1, "active": -1, "projects": []})

    @property
    def project(self):
        return self.book["projects"][self.book["active"]] if self.book["projects"] else None

    @property
    def dialog(self):
        return self.project["dialogs"][self.project["active"]] if self.project else None

    def change(self, action, value=None, *, draft=None):
        """Persist edits and navigation together. A failed write leaves the old view."""
        data = copy.deepcopy(self.book)
        projects = data["projects"]
        if projects:
            project = projects[data["active"]]
            dialogs = project["dialogs"]
            current = dialogs[project["active"]]
            if draft is not None:
                check_text(draft)
                current["draft"] = draft
        elif action != "project":
            raise Invalid("Сначала создайте проект.")

        def new_dialog(name):
            return {"name": title(name), "entries": [], "draft": ""}

        if action in ("project", "dialog", "rename_project", "rename_dialog"):
            items = projects if action.endswith("project") else dialogs
            if any(p["name"].casefold() == title(value).casefold() for p in items):
                raise Invalid("Такое название уже занято.")
        if action == "project":
            data["active"] = len(projects)
            projects.append({"name": title(value), "active": 0, "dialogs": [new_dialog("Общий")]})
        elif action == "dialog":
            project["active"] = len(dialogs)
            dialogs.append(new_dialog(value))
        elif action == "rename_project":
            project["name"] = value
        elif action == "rename_dialog":
            current["name"] = value
        elif action == "remove_project":
            del projects[data["active"]]
            data["active"] = min(data["active"], len(projects) - 1)
        elif action == "remove_dialog":
            del dialogs[project["active"]]
            if not dialogs:
                dialogs.append(new_dialog("Общий"))
            project["active"] = min(project["active"], len(dialogs) - 1)
        elif action == "pick_project":
            data["active"] = value
        elif action == "pick_chat":
            # Direct navigation from the grouped sidebar is a single durable
            # operation, including the draft from the previously active chat.
            i, j = value
            if type(i) is not int or not 0 <= i < len(projects):
                raise Invalid("Проект недоступен.")
            if type(j) is not int or not 0 <= j < len(projects[i]["dialogs"]):
                raise Invalid("Диалог недоступен.")
            data["active"] = i
            projects[i]["active"] = j
        elif action == "pick_dialog":
            project["active"] = value
        elif action == "save":
            if not current["draft"].strip():
                raise Invalid("Введите сообщение.")
            current["entries"].append({
                "at": datetime.now().strftime("%d.%m.%Y  %H:%M"), "text": current["draft"],
            })
            current["draft"] = ""
        elif action != "edit":
            raise Invalid("Неизвестное действие.")
        if data != self.book:
            self._write(data)
