"""Installed Linux GUI acceptance on the private display created by gui.sh."""

from collections import deque
from http.server import BaseHTTPRequestHandler, HTTPServer
import json
import os
from pathlib import Path
import socket
import subprocess
import sys
import threading
import time

import gi
gi.require_version("Atspi", "2.0")
from gi.repository import Atspi, GLib

ROOT = Path(os.environ["TMPDIR"])
MENU, LAUNCHER = sys.argv[1:]
OTP = "L" * 24
COOKIE = "M" * 43
CSRF = "T" * 32
EPOCH = 1
WRITES = []
UNEXPECTED = []


class PanelStand(BaseHTTPRequestHandler):
    """Minimal, synthetic loopback peer. This fixture only records note writes."""
    def log_message(self, *_args):
        pass

    def reply(self, code, data, cookie=None):
        body = json.dumps(data).encode()
        self.send_response(code)
        if cookie:
            self.send_header("Set-Cookie", cookie + "; Path=/ui; HttpOnly; SameSite=Strict")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def route(self):
        operation = self.command + " " + self.path
        cookie = f"atrice_panel_{self.server.server_port}={COOKIE}"
        valid = self.headers.get("Cookie") == cookie and self.headers.get("X-CSRF-Token") == CSRF
        payload = self.rfile.read(int(self.headers.get("Content-Length", 0)))
        identity = {"build": "0.1.33", "identity": ["bot_" + "0" * 32, EPOCH, "rev_" + "1" * 32],
                    "actions": ["run.read", "run.start"], "csrf": CSRF, "writable": True,
                    "features": ["run.sse.v1", "threads.list.v1", "runs.list.v1"]}
        if operation == "GET /ui/session":
            if not self.headers.get("Cookie"):
                return self.reply(401, {"code": "session_ended"})
            if valid:
                return self.reply(200, identity)
        if operation == "POST /ui/login" and json.loads(payload) == {"code": OTP}:
            return self.reply(200, identity, cookie)
        if operation == "DELETE /ui/session" and valid:
            return self.reply(200, {})
        if operation == "POST /ui/notes" and valid:
            WRITES.append(json.loads(payload))
            return self.reply(201, {"note_id": "33333333-5555-4666-8777-888888888888", "revision": 1})
        UNEXPECTED.append(operation)
        self.reply(403, {})

    do_GET = do_POST = do_DELETE = route


def eventually(find, title):
    end = time.monotonic() + 12
    context = GLib.MainContext.default()
    while time.monotonic() < end:
        while context.pending():
            context.iteration(False)
        try:
            result = find()
            if result:
                return result
        except GLib.Error:
            pass
        time.sleep(0.08)
    raise AssertionError("Timed out: " + title)


def widget(name, role=None):
    def find():
        queue = deque([Atspi.get_desktop(0)])
        while queue:
            node = queue.popleft()
            if not node:
                continue
            if node.get_name() == name and node.get_state_set().contains(Atspi.StateType.SHOWING):
                if not role or node.get_role_name().endswith(role):
                    return node
            queue.extend(node.get_child_at_index(n) for n in range(node.get_child_count()))
    return eventually(find, name)


def click(text):
    assert widget(text, "button").get_action_iface().do_action(0)
    time.sleep(0.2)


def fill(text, content, role="text"):
    control = widget(text, role)
    assert control.get_component_iface().grab_focus()
    assert control.get_editable_text_iface().set_text_contents(content)
    time.sleep(0.12)


def command(*args):
    subprocess.run(args, check=True, timeout=10, stderr=subprocess.DEVNULL)
    time.sleep(0.16)


def hotkey(keys):
    command("xdotool", "key", "--clearmodifiers", keys)


def focus():
    command("xdotool", "search", "--onlyvisible", "--name", "^Atrice$", "windowactivate", "--sync")


def select_target(host, port):
    click("Выбрать экземпляр…")
    field = widget("Одноразовый код панели", "password text")
    pid = field.get_process_id()
    assert pid != host
    fill("Порт", str(port))
    fill("Одноразовый код панели", OTP, "password text")
    hotkey("Return")
    widget("Сверьте экземпляр")
    for path in ("cmdline", "environ"):
        raw = (Path("/proc") / str(pid) / path).read_bytes()
        for secret in (b"DESKTOP_SENTINEL", OTP.encode(), CSRF.encode(), COOKIE.encode()):
            assert secret not in raw
    click("Выбрать экземпляр")
    widget("Цель проверена.")


def exercise(port):
    global EPOCH
    archive = Path(os.environ["XDG_DATA_HOME"]) / "atrice-desktop/projects.json"
    vm = ROOT / "project/.v2-state/vm-01"
    vm.mkdir(parents=True, mode=0o700)
    (vm / "resources").write_text("2 4096 12\n")
    (vm / "upstream").touch()
    os.environ["DESKTOP_SENTINEL"] = "not forwarded"
    command("gio", "launch", MENU)
    host = widget("Создать проект").get_process_id()
    command(LAUNCHER)
    assert widget("Atrice", "frame").get_process_id() == host
    focus()
    hotkey("ctrl+shift+n")
    fill("Название", "Atlas")
    hotkey("Return")
    widget("Общий")
    hotkey("ctrl+n")
    fill("Название", "New Chat")
    hotkey("Return")
    widget("New Chat")
    fill("Сообщение", "Only local")
    hotkey("ctrl+Return")
    widget("Only local", "label")
    fill("Сообщение", "Pending local draft")
    hotkey("ctrl+d")
    fill("Каталог ВМ", str(vm))
    hotkey("Return")
    widget("Записать")
    assert json.loads(archive.read_text())["projects"][0]["dialogs"][1]["draft"] == "Pending local draft"
    assert not (vm / "new-claude-chat").exists()
    click("Записать")
    eventually(lambda: (vm / "new-claude-chat").is_file(), "new CLI draft")
    assert (vm / ("draft-claude-" + (vm / "new-claude-chat").read_text())).read_text() == "Pending local draft"
    time.sleep(0.85)  # Check after the former 750 ms autosave deadline.
    widget("Готово. Проверьте новый чат в CLI. Отправки не было.")
    focus()
    hotkey("ctrl+shift+b")
    widget("Окно Bot недоступно. Проверьте установку и сеанс D-Bus.")
    widget("Bot не подключён.")
    # Bound but not listening. A new process must fail closed without
    # selecting an instance, persisting a code or taking down Atrice.
    with socket.socket() as unavailable:
        unavailable.bind(("127.0.0.1", 0))
        click("Выбрать экземпляр…")
        fill("Порт", str(unavailable.getsockname()[1]))
        fill("Одноразовый код панели", OTP, "password text")
        hotkey("Return")
        widget("Нет связи с Bot. Проверьте процесс и порт панели.")
    select_target(host, port)
    click("Передать название…")
    widget("Проект: Atlas")
    focus()
    hotkey("ctrl+shift+n")
    fill("Название", "Next")
    hotkey("Return")
    widget("Bot не подключён.")
    assert not WRITES
    focus()
    hotkey("ctrl+k")
    hotkey("Up")
    hotkey("Return")
    widget("Only local", "label")
    hotkey("ctrl+j")
    hotkey("Up")
    hotkey("Return")
    widget("Черновики диалога")
    hotkey("ctrl+k")
    hotkey("Down")
    hotkey("Return")
    assert json.loads(archive.read_text())["active"] == 1
    select_target(host, port)
    click("Передать название…")
    widget("Проект: Next")
    click("Отмена")
    widget("Передача отменена.")
    assert not WRITES
    click("Передать название…")
    fill("Название для Bot", "Anonymous")
    widget("Проект: Anonymous")
    click("Сохранить заметку")
    widget("Заметка сохранена в Bot.")
    click("Передать название…")
    widget("Проект: Next")
    EPOCH += 1
    click("Сохранить заметку")
    widget("Изменились экземпляр или сеанс. Выберите цель заново.")
    assert WRITES == [{"text": "Проект: Anonymous"}] and not UNEXPECTED
    focus()
    hotkey("ctrl+q")
    time.sleep(.5)
    data = archive.read_text()
    assert all(text not in data for text in (OTP, COOKIE, CSRF, "Anonymous", "bot_", "rev_"))
    assert json.loads(data)["projects"][0]["dialogs"][1]["draft"] == "Pending local draft"
    proc = subprocess.Popen([LAUNCHER])
    try:
        assert widget("Next").get_process_id() == proc.pid
        focus()
        hotkey("ctrl+b")
        widget("Bot не подключён.")
        hotkey("ctrl+q")
        assert proc.wait(8) == 0
    finally:
        if proc.poll() is None:
            proc.terminate()
            proc.wait(3)
    print("Verified installation, menu, keyboard, local history, CLI handoff, consent, identity drift, restart.")


if __name__ == "__main__":
    assert str(Path.home()) == str(ROOT / "Home Test") and ROOT.name.startswith("tmp.")
    assert not os.environ.get("SSH_AUTH_SOCK")
    Atspi.init()
    with HTTPServer(("127.0.0.1", 0), PanelStand) as stand:
        threading.Thread(target=stand.serve_forever, daemon=True).start()
        try:
            exercise(stand.server_port)
        finally:
            stand.shutdown()
