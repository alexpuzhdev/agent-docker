"""AT-SPI exercise of the installed launcher and ten abrupt demo exits."""

from contextlib import contextmanager
import json
import os
from pathlib import Path
import subprocess
import sys
import time

sys.path.insert(0, str(Path(__file__).resolve().parent))
from gui import Atspi, LAUNCHER, MENU, ROOT, click, command, eventually, fill, hotkey, widget

DATA = Path(os.environ["XDG_DATA_HOME"])
PROFILE = DATA / "atrice-desktop-preview"
ARCHIVE = DATA / "atrice-desktop/projects.json"
PORTABLE = ROOT / "atrice-desktop-demo/run-demo"


@contextmanager
def opened(option, heading):
    if option is None:
        proc = subprocess.Popen([PORTABLE], env=dict(os.environ, XDG_DATA_HOME=str(ROOT / "portable")))
    else:
        proc = subprocess.Popen([LAUNCHER, option])
    try:
        assert widget(heading, "frame").get_process_id() == proc.pid
        command("xdotool", "search", "--onlyvisible", "--name", "^" + heading + "$",
                "windowactivate", "--sync")
        yield proc
        if proc.poll() is None:
            hotkey("ctrl+q")
            assert proc.wait(8) == 0
    finally:
        if proc.poll() is None:
            proc.terminate()
            proc.wait(3)


def local():
    # A copy with the exact A26 schema. No read or write to the user's data.
    ARCHIVE.parent.mkdir(mode=0o700)
    original = {"schema": 1, "active": 0, "projects": [{"name": "Личный", "active": 0,
                "dialogs": [{"name": "Общий", "draft": "Локальный черновик",
                             "entries": [{"at": "01.01.2026  12:00", "text": "Ранее сохранено"}]}]}]}
    ARCHIVE.write_text(json.dumps(original))
    ARCHIVE.chmod(0o600)
    with opened("--workspace", "Atrice"):
        widget("Ранее сохранено", "label")
        widget("Агент не подключён")
        assert not widget("Отправить", "button").get_state_set().contains(Atspi.StateType.SENSITIVE)
        click("Новый чат")
        fill("Название", "Новый локальный")
        hotkey("Return")
        widget("Новый локальный", "label")
        fill("Текст запроса", "Сохранить в архиве")
        hotkey("ctrl+s")
        widget("Сохранить в архиве", "label")
        click("К черновикам")
        widget("В CLI…", "button")
        widget("Сохранить в архиве", "label")
        click("Изменить проект или диалог")
        click("Рабочая область")
        widget("Агент не подключён")
    saved = json.loads(ARCHIVE.read_bytes())
    assert saved["schema"] == 1
    assert saved["projects"][0]["dialogs"][0] == original["projects"][0]["dialogs"][0]
    assert saved["projects"][0]["dialogs"][1]["entries"][0]["text"] == "Сохранить в архиве"
    assert not PROFILE.exists()
    print("Verified --workspace, existing A26 data, unchanged profile format and round trip.", flush=True)


def demo():
    saved = ARCHIVE.read_bytes()
    title = "Atrice · Учебный стенд"
    record = PROFILE / "demo.json"

    def current():
        return json.loads(record.read_bytes())["projects"]["mayak"]["chats"][0]

    with opened("--demo", title):
        widget("Скидка больше суммы")
        click("Открыть diff")
        click("Отклонить")
        hotkey("ctrl+1")
        fill("Текст запроса", "Проверка из установленного приложения")
        hotkey("ctrl+Return")
        click("Ответ стенда")
        click("Проверить изменения")
        click("Одобрить SHA…")
        widget("Подтвердить учебный снимок?")
        click("Одобрить этот SHA")
        widget("Снимок одобрен")
        assert current()["task"]["phase"] == "APPROVED"
        changed = PROFILE / "mayak/pay-42/test_invoice.py"
        with changed.open("ab") as out:
            out.write(b"# Untracked edit\n")
        hotkey("F5")
        widget("Снимок изменён")
        assert current()["task"]["phase"] == "STALE"
        click("Орбита")
        click("Запросить отмену")
        widget("Отмена запрошена")
        click("Ответ стенда")
        widget("Отмена подтверждена")
        click("Маяк")
        fill("Текст запроса", "Новый запрос после смены SHA")
        hotkey("ctrl+Return")
        widget("В работе")
        fill("Текст запроса", "Текст перед перезапуском")
        eventually(lambda: current()["draft"] == "Текст перед перезапуском", "durable draft")
    before = record.read_bytes()
    owner = PROFILE / "mayak/owner/invoice.py"
    previous = owner.read_bytes()
    for _ in range(10):
        with opened("--demo", title) as proc:
            widget("В работе")
            assert record.read_bytes() == before
            proc.kill()
            assert proc.wait(5) < 0
        time.sleep(0.1)
    with opened("--demo", title):
        widget("В работе")
        assert record.read_bytes() == before
        assert changed.read_bytes().endswith(b"# Untracked edit\n")
        assert previous == owner.read_bytes()
        assert ARCHIVE.read_bytes() == saved
        hotkey("ctrl+4")
        click("Подключить")
        widget("Подключён · только эхо")
        click("Отсоединить")
        widget("Клиент отсоединён. Задача сохранена.")
    assert record.read_bytes() == before
    print("Verified installed --demo, real confirmation, stale SHA, separate cancellation, "
          "ten SIGKILL restarts, retained edits, no duplicate tasks, VTE.", flush=True)


def portable():
    saved = ARCHIVE.read_bytes(), (PROFILE / "demo.json").read_bytes()
    with opened(None, "Atrice · Учебный стенд"):
        widget("Скидка больше суммы")
        click("Открыть diff")
        widget("Одобрить SHA…")
        hotkey("ctrl+4")
        click("Подключить")
        widget("Подключён · только эхо")
        click("Отсоединить")
        widget("Клиент отсоединён. Задача сохранена.")
    assert (ROOT / "portable/atrice-desktop-preview/demo.json").is_file()
    assert not (ROOT / "portable/atrice-desktop").exists()
    assert saved == (ARCHIVE.read_bytes(), (PROFILE / "demo.json").read_bytes())
    # Tamper solely with the throwaway copy unpacked by desk.sh.
    env = dict(os.environ, XDG_DATA_HOME=str(ROOT / "unused"))
    assert subprocess.run([PORTABLE, "unexpected"], env=env, timeout=5).returncode == 2
    (PORTABLE.parent / "app/desk_pty.py").write_text("# damaged\n")
    failed = subprocess.run([PORTABLE], env=env, capture_output=True, timeout=5)
    assert failed.returncode == 1 and b"desk_pty.py" in failed.stdout
    assert not (ROOT / "unused").exists()
    print("Verified standalone run-demo, isolated data, argument and checksum checks.", flush=True)


if __name__ == "__main__":
    assert DATA == ROOT / "data" and Path.home() == ROOT / "Home Test" and ROOT.name.startswith("tmp.")
    assert Path(MENU).is_file()
    Atspi.init()
    local()
    demo()
    portable()
