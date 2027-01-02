"""Offline, per-user installer for the unpacked Linux bundle."""

import hashlib
import os
from pathlib import Path
import platform
import re
import shutil
import stat
import sys
import tempfile

SOURCE = Path(__file__).resolve().parent
APP = SOURCE / "app"
FILES = {"main.py", "notebook.py", "handoff.py", "panel.py", "consent.py",
         "desk_app.py", "desk_demo.py", "desk_panes.py", "desk_widgets.py", "desk_git.py", "desk_local.py", "desk_model.py",
         "desk_pty.py", "desk_terminal.py", "desk_view.py", "desk_window.py", "desk.css",
         "widgets.py", "share.py", "atrice.css", "atrice.svg", "atrice-note"}


def require(condition, text):
    if not condition:
        raise SystemExit(text)


def verify():
    checks = (SOURCE / "MANIFEST.sha256").read_text().splitlines()
    expected = {"install.py", "install.sh", "README.md", "WORKSPACE.md", "DESKTOP_DEMO.md"}
    expected |= {"app/" + name for name in FILES}
    for line in checks:
        digest, _, name = line.partition("  ")
        path = SOURCE / name
        require(name in expected and path.is_file() and not path.is_symlink()
                and hashlib.sha256(path.read_bytes()).hexdigest() == digest,
                "Нарушена целостность пакета.")
        expected.remove(name)
    require(not expected, "Неполный пакет.")
    match = re.search(r'^VERSION = "(0\.1\.[0-9]+)"$', (APP / "main.py").read_text(), re.M)
    require(match, "Не найдена версия пакета.")
    return match[1]


def directory(path):
    require(path.is_absolute() and ".." not in path.parts and str(path).isprintable()
            and not set(str(path)) & set('"\\$`%'), "Нужен обычный абсолютный путь.")
    path.mkdir(parents=True, exist_ok=True, mode=0o700)
    info = path.lstat()
    require(stat.S_ISDIR(info.st_mode) and info.st_uid == os.geteuid() and not info.st_mode & 0o022,
            f"Проверьте владельца, ссылки и права каталога {path}.")


def same(path, data, executable):
    if not path.exists() and not path.is_symlink():
        return False
    info = path.lstat()
    require(stat.S_ISREG(info.st_mode) and info.st_uid == os.geteuid() and info.st_nlink == 1
            and not info.st_mode & 0o022 and bool(info.st_mode & 0o100) == executable
            and info.st_size == len(data) and path.read_bytes() == data,
            f"Уже существует другой файл. Оставлен без изменений: {path}")
    return True


def put(path, data, executable):
    with tempfile.NamedTemporaryFile(dir=path.parent) as tmp:
        tmp.write(data)
        tmp.flush()
        os.fchmod(tmp.fileno(), 0o700 if executable else 0o600)
        os.fsync(tmp.fileno())
        os.link(tmp.name, path)


def main(remove):
    version = verify()
    home = Path.home()
    data = Path(os.environ.get("XDG_DATA_HOME") or home / ".local/share")
    folder = home / ".local/lib/atrice-desktop" / version
    launcher = home / ".local/bin/atrice-desktop"
    menu = data / "applications/io.github.alexpuzhdev.Atrice.desktop"
    for path in (folder.parent, launcher.parent, menu.parent):
        directory(path)
    script = f'#!/bin/sh\nexec /usr/bin/python3 -I -B "{folder}/main.py" "$@"\n'
    entry = (f'[Desktop Entry]\nType=Application\nName=Atrice\nExec="{launcher}"\n'
             f'Icon={folder}/atrice.svg\nTerminal=false\nCategories=Development;\n')
    extra = [(launcher, script.encode(), True), (menu, entry.encode(), False)]
    missing = [item for item in extra if not same(*item)]
    installed = folder.exists() or folder.is_symlink()
    if installed:
        directory(folder)
        require({file.name for file in folder.iterdir()} == FILES and all(
            same(folder / name, (APP / name).read_bytes(), name == "atrice-note") for name in FILES
        ), "Состав установленной версии изменён. Файлы оставлены на месте.")
    if remove:
        for item in extra:
            if item not in missing:
                item[0].unlink()
        if installed:
            for name in FILES:
                (folder / name).unlink()
            folder.rmdir()
        print("Atrice Desktop удалён. Локальные проекты и CLI сохранены.")
        return
    require(sys.platform == "linux" and platform.machine() == "x86_64"
            and sys.version_info >= (3, 10), "Нужны Linux x86-64 и Python 3.10 или новее.")
    try:
        import gi
        gi.require_version("Gtk", "3.0")
        gi.require_version("GdkPixbuf", "2.0")
        from gi.repository import GdkPixbuf, Gtk
        require(Gtk.get_minor_version() >= 24, "Нужен GTK 3.24.")
        GdkPixbuf.Pixbuf.new_from_file(str(APP / "atrice.svg"))
    except (ImportError, ValueError, RuntimeError):
        raise SystemExit("Установите python3-gi, gir1.2-gtk-3.0 и librsvg2-common.") from None
    if not installed:
        with tempfile.TemporaryDirectory(dir=folder.parent) as temp:
            stage = Path(temp) / "app"
            stage.mkdir(mode=0o700)
            for name in FILES:
                shutil.copyfile(APP / name, stage / name)
                (stage / name).chmod(0o700 if name == "atrice-note" else 0o600)
            stage.rename(folder)
    for item in missing:
        put(*item)
    print(f"Atrice Desktop {version} установлен. Откройте Atrice в меню или запустите {launcher}")


if __name__ == "__main__":
    require(os.geteuid() != 0, "Запустите установку от своего пользователя без sudo.")
    require(sys.argv[1:] in ([], ["--remove"]), "Использование: ./install.sh [--remove]")
    os.umask(0o077)
    try:
        main(bool(sys.argv[1:]))
    except (OSError, UnicodeError) as exc:
        raise SystemExit("Установка не завершена. Проверьте пакет, пути и права доступа.") from exc
