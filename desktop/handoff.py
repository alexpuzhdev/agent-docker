"""One local, unsent draft for the existing Atrice terminal (Linux)."""

import fcntl
import os
import re
import stat
import uuid

from notebook import Invalid, check_text

POINTER = "new-claude-chat"
DIR = os.O_DIRECTORY | os.O_NOFOLLOW | os.O_RDONLY
CHANGED = "Цель изменилась. Проверьте путь и повторите выбор."
BUSY = "Новый чат открыт или занят. Сохранённые записи не заменяются."


def _folder(path):
    if (not path.startswith("/") or not path.isprintable() or len(path.encode()) > 4096
            or any(part in ("", ".", "..") for part in path.split("/")[1:])):
        raise Invalid("Укажите абсолютный путь без ссылок и сокращений.")
    match = re.fullmatch(r"vm-([0-9]{2,3})", os.path.basename(path))
    if not match or not 1 <= int(match[1]) <= 254:
        raise Invalid("Выберите каталог состояния одной ВМ, например .v2-state/vm-01.")
    fd = os.open("/", DIR)
    try:
        for part in path.split("/")[1:]:
            nxt = os.open(part, DIR, dir_fd=fd)
            os.close(fd)
            fd = nxt
        _owner(os.fstat(fd))
        return fd
    except Exception:
        os.close(fd)
        raise


def _owner(info, regular=False):
    if (info.st_uid != os.geteuid() or info.st_mode & 0o022
            or (regular and (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1))):
        raise Invalid("Нужна цель владельца без ссылок и общей записи.")
    return info.st_dev, info.st_ino, info.st_ctime_ns


def _info(fd, name):
    try:
        return os.stat(name, dir_fd=fd, follow_symlinks=False)
    except FileNotFoundError:
        return None


def _snapshot(fd):
    _owner(os.fstat(fd))
    marker = _info(fd, "resources")
    if not marker or _info(fd, "removed"):
        raise Invalid("У этой ВМ нет действующего файла resources.")
    stamp = _owner(marker, True)
    pointer = _info(fd, POINTER)
    if pointer is None:
        return stamp, None, None
    pin = _owner(pointer, True)
    handle = os.open(POINTER, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=fd)
    try:
        if pin != _owner(os.fstat(handle), True):
            raise Invalid(CHANGED)
        value = os.read(handle, 65)
    finally:
        os.close(handle)
    if not re.fullmatch(rb"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}", value):
        raise Invalid(BUSY)
    return stamp, pin, value.decode("ascii")


def _publish(fd, name, raw):
    # Stage locally. link(2) never replaces a file, even in a race with CLI.
    tmp = ".atrice-" + uuid.uuid4().hex
    handle = os.open(tmp, os.O_CREAT | os.O_WRONLY | os.O_EXCL, 0o600, dir_fd=fd)
    try:
        with os.fdopen(handle, "wb") as dst:
            dst.write(raw)
            dst.flush()
            os.fsync(handle)
            info = os.fstat(handle)
        os.link(tmp, name, src_dir_fd=fd, dst_dir_fd=fd, follow_symlinks=False)
        return info
    finally:
        os.unlink(tmp, dir_fd=fd)


class Handoff:
    """Keep the selected directory open through the confirmation dialog."""

    def __init__(self, path, text):
        check_text(text)
        if not text.strip() or text.lstrip().startswith("/"):
            raise Invalid("Подготовьте текст сообщения без команды в начале.")
        self.path, self.text = path, text
        self.fd = _folder(path)
        try:
            self.pin = _snapshot(self.fd)
            self.chat = self.pin[2] or str(uuid.uuid4())
            self.draft = "draft-claude-" + self.chat
            self._free()
        except Exception:
            self.close()
            raise

    def _free(self):
        if _info(self.fd, self.draft) or _info(self.fd, self.draft + ".json"):
            raise Invalid(BUSY)

    def _verify(self, pin):
        now = _folder(self.path)
        try:
            if not os.path.samestat(os.fstat(now), os.fstat(self.fd)) or _snapshot(now) != pin:
                raise Invalid(CHANGED)
        finally:
            os.close(now)

    def deliver(self):
        self._verify(self.pin)
        name = self.draft + ".lock"
        flags = os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW | os.O_NONBLOCK
        lock = os.open(name, flags, 0o600, dir_fd=self.fd)
        ours = {}
        try:
            pin = _owner(os.fstat(lock), True)
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                raise Invalid(BUSY) from None
            self._verify(self.pin)
            self._free()
            if pin != _owner(os.stat(name, dir_fd=self.fd, follow_symlinks=False), True):
                raise Invalid(CHANGED)
            ours[self.draft] = _publish(self.fd, self.draft, self.text.encode())
            self._verify(self.pin)
            if not self.pin[2]:
                ours[POINTER] = _publish(self.fd, POINTER, self.chat.encode("ascii"))
                self._verify((self.pin[0], _owner(os.stat(POINTER, dir_fd=self.fd,
                                                         follow_symlinks=False), True), self.chat))
            os.fsync(self.fd)
        except Exception:
            for filename, info in reversed(ours.items()):
                found = _info(self.fd, filename)
                if found and os.path.samestat(found, info):
                    os.unlink(filename, dir_fd=self.fd)
            raise
        finally:
            os.close(lock)

    def close(self):
        os.close(self.fd)
