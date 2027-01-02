"""Drive run-demo with the keyboard on Xvfb. Capture the actual client window."""

import json
import os
from pathlib import Path
import subprocess
import sys
import time

sys.path.insert(0, str(Path(__file__).resolve().parent))
from gui import Atspi, LAUNCHER, MENU, ROOT, click, command, eventually, fill, hotkey, widget

TITLE = "Atrice · Учебный стенд"
CHATS = ["Скидка больше суммы", "Округление налога", "Пробелы в поиске", "Порядок выдачи"]
EDITOR = "Текст запроса"


def bounds(control):
    return control.get_component_iface().get_extents(Atspi.CoordType.SCREEN)


def focus(name):
    item = widget(name)
    eventually(lambda: item.get_state_set().contains(Atspi.StateType.FOCUSED), "focus " + name)


def search(query):
    hotkey("ctrl+k")
    focus("Поиск чатов")
    fill("Поиск чатов", query)
    hotkey("Return")
    focus(EDITOR)


def exercise(width, height):
    size = f"{width}x{height}"
    data = ROOT / size
    record = data / "atrice-desktop-preview/demo.json"
    app = subprocess.Popen([LAUNCHER], env=dict(os.environ, XDG_DATA_HOME=str(data)))
    try:
        frame = widget(TITLE, "frame")
        assert frame.get_process_id() == app.pid
        wid = subprocess.check_output(["xdotool", "search", "--onlyvisible", "--name",
                                       "^" + TITLE + "$"], timeout=5).decode().splitlines()[-1]
        command("xdotool", "windowactivate", "--sync", wid)
        command("xdotool", "windowmove", wid, "0", "0")
        command("xdotool", "mousemove", "1980", "1150")
        command("xdotool", "windowsize", wid, str(width), str(height))
        time.sleep(.25)
        window = bounds(frame)

        def inside(name, role=None):
            rect = bounds(widget(name, role))
            assert rect.width > 0 and rect.height > 0, name
            assert (window.x <= rect.x <= window.x + window.width - rect.width and
                    window.y <= rect.y <= window.y + window.height - rect.height), name
            return rect

        def capture(name):
            time.sleep(.15)
            assert app.poll() is None
            area = subprocess.check_output(["xdotool", "getwindowgeometry", "--shell", wid],
                                           timeout=5).decode().splitlines()
            assert f"WIDTH={width}" in area and f"HEIGHT={height}" in area, area
            if MENU != "-":
                command("import", "-window", wid, str(Path(MENU) / f"{size}-{name}.png"))
            print(size, name, flush=True)

        focus(EDITOR)
        for title in CHATS:
            inside(title, "button")
        field = inside(EDITOR)
        assert field.width <= 752 and field.y > .68 * height
        inside("Проверить изменения")
        capture("chat")
        hotkey("ctrl+shift+l")
        inside("Проекты и чаты")
        hotkey("ctrl+shift+l")
        inside("Скрыть проекты")
        hotkey("ctrl+2")
        focus("Изменения")
        inside("Проекты и чаты" if width < 1390 else "Скрыть проекты")
        inside("Текст запроса")
        inside("Одобрить SHA…")
        before = inside("Построчный diff")
        assert before.x >= field.width // 2 and before.width > 385
        capture("changes")
        # Drag the native Gtk.Paned separator, then verify width and file survive closing.
        x, y = before.x - 1, before.y + 10
        command("xdotool", "mousemove", str(x), str(y), "mousedown", "1",
                "mousemove", "--sync", str(x + 30), str(y), "sleep", ".1",
                "mousemove", "--sync", str(x + 80), str(y), "mouseup", "1")
        command("xdotool", "mousemove", "1980", "1150")
        after = inside("Построчный diff")
        assert after.width + 45 < before.width, (before.x, before.y, before.width, after.width)
        click("test_invoice.py  ·  новый")
        click("Открыть файл")
        hotkey("ctrl+2")
        focus(EDITOR)
        hotkey("ctrl+2")
        file = widget("Файл", "text")
        assert "test_regular_discount" in Atspi.Text.get_text(file, 0, -1)
        assert abs(bounds(file).width - after.width) < 5
        hotkey("ctrl+3")
        inside("План учебной задачи")
        capture("task")
        click("Контекст")
        inside("18 400 / 128 000 токенов")
        capture("context")
        hotkey("ctrl+1")
        focus(EDITOR)
        hotkey("ctrl+b")
        focus("Вопрос AtriceBot")
        question = "Как передать только выбранные строки?"
        fill("Вопрос AtriceBot", question)
        hotkey("Return")
        inside(question, "label")
        focus("Вопрос AtriceBot")
        assert question not in record.read_text()
        capture("bot")
        hotkey("Escape")
        focus(EDITOR)
        hotkey("ctrl+4")
        focus("Подключить")
        click("Подключить")
        inside("Подключён · только эхо")
        command("xdotool", "type", "hello, Atrice")
        hotkey("Return")
        hotkey("ctrl+grave")
        focus(EDITOR)
        hotkey("ctrl+grave")
        inside("Подключён · только эхо")
        assert "Эхо  hello, Atrice" in Atspi.Text.get_text(widget("Учебный PTY"), 0, -1)
        inside("Отсоединить")
        capture("terminal")
        click("Отсоединить")
        hotkey("ctrl+1")
        hotkey("ctrl+n")
        focus(EDITOR)
        inside("С чего начнём?")
        field = inside(EDITOR)
        assert .36 * height < field.y < .65 * height
        capture("start")
        hotkey("ctrl+4")
        assert not widget("Подключить").get_state_set().contains(Atspi.StateType.SENSITIVE)
        inside("Учебный PTY есть только у четырёх исходных чатов.")
        hotkey("ctrl+1")
        hotkey("ctrl+shift+d")
        capture("dark-start")
        fill(EDITOR, "Запрос в очереди")
        hotkey("ctrl+Return")
        inside("В очереди", "label")
        capture("waiting")
        search("скидка")
        click("Проверить изменения")
        inside("Одобрить SHA…")
        capture("dark-changes")
        click("Одобрить SHA…")
        popup = bounds(widget("Подтвердить учебный снимок?", "dialog"))
        assert popup.width <= width and popup.height <= height, (popup.width, popup.height)
        if MENU != "-":
            active = subprocess.check_output(["xdotool", "getactivewindow"], timeout=5).decode().strip()
            assert active != wid
            command("import", "-window", active, str(Path(MENU) / f"{size}-review.png"))
        # The dialog must not default to consent.
        focus("Отмена")
        hotkey("Return")
        assert json.loads(record.read_text())["projects"]["mayak"]["chats"][0]["task"]["phase"] == "REVIEW"
        click("Отклонить")
        search("новая задача")
        click("Запустить на стенде")
        inside("В работе")
        click("Запросить отмену")
        click("Ответ стенда")
        inside("Отмена подтверждена")
        hotkey("F2")
        fill("Название", "Проверка очереди")
        hotkey("Return")
        inside("Проверка очереди", "button")
        hotkey("ctrl+Tab")
        inside("В работе")
        inside("Контекст устарел   ·   Лимит —")
        capture("dark-chat")
        click("Ответ стенда")
        click("Проверить изменения")
        click("Одобрить SHA…")
        widget("Подтвердить учебный снимок?", "dialog")
        changed = data / "atrice-desktop-preview/orbita/search-17/test_search.py"
        with changed.open("ab") as file:
            file.write(b"# local edit during approval\n")
        click("Одобрить этот SHA")
        inside("Снимок изменён")
        assert json.loads(record.read_text())["projects"]["orbita"]["chats"][0]["task"]["phase"] == "STALE"
        capture("stale")
        changed.write_bytes(b"\x00")
        hotkey("F5")
        inside("Нет доступного снимка")
        fill(EDITOR, "Мой черновик\n" * 15)
        assert not widget("Отправить").get_state_set().contains(Atspi.StateType.SENSITIVE)
        capture("unknown")
        hotkey("ctrl+1")
        hotkey("ctrl+shift+Tab")
        inside("Отмена подтверждена")
        hotkey("ctrl+q")
        assert app.wait(5) == 0
    finally:
        if app.poll() is None:
            app.terminate()
            app.wait(5)


if __name__ == "__main__":
    assert Path.home() == ROOT / "Home Test" and ROOT.name.startswith("tmp.")
    assert Path(LAUNCHER) == ROOT / "atrice-desktop-demo/run-demo"
    Atspi.init()
    for geometry in ((1280, 720), (1920, 1080)):
        exercise(*geometry)
    print("Verified run-demo at both sizes, focus, pane resize, selections, queue, VTE, Bot and themes.")
