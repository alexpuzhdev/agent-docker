"""Native GTK and PTY exercise in a private display. No user profile."""

import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time
from unittest.mock import patch

sys.path.insert(0, str(Path(sys.argv[1]).resolve()))
from desk_demo import Demo
from desk_model import Phase, Session
from desk_terminal import DemoTerminal, Vte
from desk_window import Workspace, theme
from notebook import Invalid
from widgets import Gdk, GLib, Gtk, theme as base_theme


def wait(predicate, label, timeout=6):
    end = time.monotonic() + timeout
    context = GLib.MainContext.default()
    while time.monotonic() < end:
        while context.pending():
            context.iteration(False)
        if predicate():
            return
        time.sleep(0.01)
    raise AssertionError("timeout: " + label)


def pause(seconds=0.15):
    until = time.monotonic() + seconds
    wait(lambda: time.monotonic() >= until, "render")


def content(term):
    if hasattr(term, "get_text_format"):
        return term.get_text_format(Vte.Format.TEXT) or ""
    return term.get_text(None, None)[0] or ""


def key(keys):
    subprocess.run(["xdotool", "key", "--clearmodifiers", keys], check=True, timeout=5)


def capture(window, name):
    destination = os.getenv("ATRICE_DESK_SHOTS")
    if not destination or os.getenv("GDK_BACKEND") != "x11":
        return
    pause(0.22)
    pix = Gdk.pixbuf_get_from_window(window.get_window(), 0, 0,
                                    window.get_allocated_width(), window.get_allocated_height())
    pix.savev(str(Path(destination) / (name + ".png")), "png", [], [])


def click(container, name):
    def find(widget):
        if isinstance(widget, Gtk.Button) and widget.get_accessible().get_name() == name:
            return widget
        if isinstance(widget, Gtk.Container):
            for child in widget.get_children():
                match = find(child)
                if match is not None:
                    return match
        return None
    target = find(container)
    assert target is not None and target.is_sensitive(), name
    wait(target.get_mapped, "map " + name)
    target.clicked()
    pause(0.04)


def exercise(root):
    base_theme()
    theme()
    db = Demo(root)
    window = Gtk.Window(title="Atrice GTK exercise")
    window.set_default_size(1310, 825)
    desk = Workspace(window, db, tasks=db, bot=db.bot, terminal=DemoTerminal)
    window.add(desk.widget)
    window.connect("key-press-event", lambda _, event: desk.hotkeys(event))
    window.show_all()
    window.present()
    desk.focus()
    pause(0.35)
    x11 = os.getenv("GDK_BACKEND") == "x11"
    print("Display:", Gdk.Display.get_default().__class__.__name__, "GTK", Gtk.get_minor_version(),
          "VTE", Vte.get_minor_version(), flush=True)
    capture(window, "01-chat")
    click(desk.messages, "Проверить изменения")
    assert desk.inspector.kind == "changes"
    capture(window, "02-diff")
    click(desk.inspector.diff, "test_invoice.py  ·  новый")
    click(desk.inspector.diff, "Открыть файл")
    code = desk.inspector.code.get_buffer()
    start = code.get_text(*code.get_bounds(), True).index("test_regular_discount")
    end = start + len("test_regular_discount")
    code.select_range(code.get_iter_at_offset(start), code.get_iter_at_offset(end))
    desk.open_pane("bot")
    with patch("desk_window.dialog", return_value=False) as preview:
        click(desk.inspector.bot_area, "Предпросмотр…")
        assert preview.call_args.args[-1] == "test_regular_discount"
        assert not db.bot.history(desk.state.session)
    assert desk.selected_fragment is None and db.bot.pending is None
    desk.show_page(2)
    capture(window, "03-result")
    desk.show_page(0)
    desk.toggle_pane("bot")
    msg = desk.texts[1]
    expected = "скидка вычиталась"
    start = msg.get_text().index(expected)
    msg.select_region(start, start + len(expected))
    assert desk._selection() == expected, repr(desk._selection())
    with patch("desk_window.dialog", return_value=False) as preview:
        click(desk.inspector.bot_area, "Предпросмотр…")
        assert preview.call_args.args[-1] == expected
        assert not db.bot.history(desk.state.session)
    with patch("desk_window.dialog", return_value=True):
        click(desk.inspector.bot_area, "Предпросмотр…")
    assert db.bot.history(desk.state.session)[0].text == expected
    question = desk.inspector.question
    question.set_text("Что доступно в учебном режиме?")
    click(desk.inspector.bot_area, "Задать вопрос")
    assert len(db.bot.history(desk.state.session)) == 2
    assert "Что доступно" not in (root / "demo.json").read_text()
    capture(window, "04-bot")
    click(desk.inspector.bot_area, "Отозвать доступ")
    assert not db.bot.history(desk.state.session)
    desk.toggle_pane("bot")
    for i in range(20):
        target = desk.state.projects[(i + 1) % 2]
        desk.buffer.set_text("черновик " + desk.state.current.scope.chat)
        click(desk.projects, target.name)
        assert desk.state.current.scope == target.selected
        if i:
            assert desk.text() == "черновик " + target.selected.chat
        desk.show_page(1)
        assert desk.inspector.file_index == 0 and not desk.inspector.show_file
        desk.show_page(0)
    assert desk.state.current.scope.chat == "invoice"
    desk.show_page(1)
    click(desk.inspector.diff, "Отклонить")
    assert desk.text() == "черновик invoice"
    desk.show_page(0)
    desk.buffer.set_text("Проверь изменения повторно")
    desk.submit()
    assert desk.state.task.phase == Phase.RUNNING and desk.text() == ""
    click(desk.summary_area, "Ответ стенда")
    desk.show_page(1)
    with patch("desk_window.dialog", return_value=True) as approval:
        click(desk.inspector.diff, "Одобрить SHA…")
        assert desk.state.task.review.digest in approval.call_args.args[-1]
    assert desk.state.task.phase == Phase.APPROVED
    with patch("desk_window.dialog", return_value=False) as handoff:
        click(desk.summary_area, "Сводка передачи…")
        assert handoff.call_count == 1
    with patch("desk_window.dialog", return_value=True) as handoff:
        click(desk.summary_area, "Сводка передачи…")
        assert handoff.call_count == 2
        assert desk.state.task.review.digest in handoff.call_args.args[-1]
    click(desk.summary_area, "Отозвать согласие")
    assert desk.state.task.phase == Phase.REVOKED
    # The previous decision is expandable, the current one stays visible.
    click(desk.messages, "Ход задачи · 3")
    assert any("Одобрен учебный" in m.get_text() and m.get_mapped() for m in desk.texts)
    desk.show_page(0)
    desk.buffer.set_text("Новая проверка SHA")
    desk.submit()
    click(desk.summary_area, "Ответ стенда")
    desk.buffer.set_text("Черновик во время проверки SHA")
    with (Path(desk.state.tree.location) / "test_invoice.py").open("ab") as out:
        out.write(b"# Modified externally\n")
    wait(lambda: desk.state.task.phase == Phase.STALE, "background SHA refresh")
    assert desk.text() == "Черновик во время проверки SHA"
    desk.show_page(0)
    desk.buffer.set_text("Длинная заметка\n" * 35)
    desk.save_note()
    pause()
    scroll = desk.transcript.get_vadjustment()
    assert scroll.get_value() > 0 and desk.follow
    scroll.set_value(0)
    desk.show_page(3)
    pause()
    assert not desk.follow and scroll.get_value() == 0
    desk.show_page(0)
    click(desk.projects, "Орбита")
    capture(window, "05-agent")
    initial_task = desk.state.task
    desk.show_page(3)
    client = desk.terminal
    assert client is not None
    try:
        client.attach(Session(desk.state.session.scope, "open", 1))
        raise AssertionError("arbitrary client accepted")
    except Invalid:
        assert client.term is None

    def connect():
        desk.attach_button.clicked()
        wait(lambda: client.pid and "Учебный" in content(client.term), "PTY startup")
        assert "Строка UTF-8" not in content(client.term)
        return client.pid

    def detach(pid):
        desk.detach_button.clicked()
        wait(lambda: not Path(f"/proc/{pid}").exists() and client.term is None, "PTY detach")
        assert db.read().task == initial_task

    os.environ["DESK_SENTINEL"] = "never-forward"
    pid = connect()
    assert b"DESK_SENTINEL" not in Path(f"/proc/{pid}/environ").read_bytes()
    try:
        client.attach(desk.state.session)
        raise AssertionError("busy PTY was replaced")
    except Invalid:
        assert client.pid == pid
    term = client.term
    desk.set_drawer(False)
    pause()
    assert not desk.console.get_mapped() and client.pid == pid and desk.editor.is_focus()
    desk.set_drawer(True)
    wait(lambda: term.is_focus() and term.get_mapped(), "restore terminal focus")
    assert client.pid == pid and term is client.term
    if x11:
        key("a")
        key("b")
        key("Return")
        wait(lambda: "Эхо  ab" in content(term), "keyboard input")
        Gtk.Clipboard.get(Gdk.SELECTION_CLIPBOARD).set_text("Привет, мир!", -1)
        key("ctrl+shift+v")
        pause()
        key("Return")
        wait(lambda: "Эхо  Привет, мир!" in content(term), "clipboard paste")
        before = term.get_column_count()
        window.resize(1170, 748)
        wait(lambda: term.get_column_count() != before, "resize")
        wait(lambda: f"{term.get_column_count()} × " in content(term), "PTY size signal")
    term.feed_child("Строка UTF-8\n".encode())
    wait(lambda: "Эхо  Строка UTF-8" in content(term), "UTF-8")
    capture(window, "06-terminal")
    marker = root / "never-created"
    term.feed_child(f"touch {marker}\n".encode())
    term.feed_child(b"\x1b]2;untrusted-title\x07\n")
    term.feed_child(("scroll\n" * 80 + "конец\n").encode())
    wait(lambda: "Эхо  конец" in content(term), "scrollback")
    title = (term.dup_termprop_string(Vte.TERMPROP_XTERM_TITLE)
             if hasattr(term, "dup_termprop_string") else term.get_window_title())
    assert not marker.exists() and title != "untrusted-title"
    assert term.get_vadjustment().get_upper() > term.get_vadjustment().get_page_size()
    with patch.object(db.bot, "history", side_effect=OSError):
        desk.toggle_pane("bot")
        assert client.pid == pid
        desk.toggle_pane("bot")
    detach(pid)
    for _ in range(20):
        detach(connect())
    pid = connect()
    desk.select(desk.state.projects[0].selected)
    wait(lambda: not Path(f"/proc/{pid}").exists() and client.term is None, "switch detached")
    assert not client.term
    desk.show_page(3)
    pid = connect()
    assert desk.close()
    window.destroy()
    wait(lambda: not Path(f"/proc/{pid}").exists() and client.term is None, "window detached")
    db.close()
    reopened = Demo(root)
    reopened.select(reopened.read().projects[1].selected, "")
    assert reopened.read().task == initial_task
    reopened.close()
    print("Verified GTK, scopes, approval, Bot preview + revoke + fault, PTY UTF-8, busy, "
          "scroll, 20 reconnects, task survives switch and close.", flush=True)


if __name__ == "__main__":
    with tempfile.TemporaryDirectory() as tmp:
        exercise(Path(tmp))
