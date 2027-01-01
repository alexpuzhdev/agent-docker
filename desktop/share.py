"""Trusted, short-lived selection and consent process. No notebook handle."""

import re
import resource
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from consent import describe, suitable, target
from widgets import (Child, Gdk, GLib, Gtk, HERE, box, brand, button, edit, label,
                     put, send, status, theme, watch)


class Share:
    def __init__(self):
        self.broker = None
        self.peer = self.nonce = self.proposal = None
        self.phase = "login"
        self.window = Gtk.Window(title="Выбор экземпляра · Atrice")
        self.window.set_default_size(506, -1)
        self.window.set_position(Gtk.WindowPosition.CENTER)
        self.window.connect("delete-event", self.dismiss)
        self.window.connect("key-press-event", self.keypress)
        watch(sys.stdin.buffer, self.host, lambda: self.finish(None))
        self.form("Панель AtriceBot")
        self.info("Укажите порт доверенного процесса на этом компьютере. "
                  "Код вводится только здесь. Сверьте цель перед подключением.")
        put(self.page, label("Порт на 127.0.0.1", "caption"))
        self.port = put(self.page, edit("Порт", "Например, 8787", 5))
        self.port.set_text("8787")
        self.port.connect("activate", lambda _: self.code.grab_focus())
        put(self.page, label("Одноразовый код панели", "caption"))
        self.code = put(self.page, edit("Одноразовый код панели", "24 символа", 64))
        self.code.set_visibility(False)
        self.code.set_input_purpose(Gtk.InputPurpose.PASSWORD)
        self.code.set_input_hints(Gtk.InputHints.NO_SPELLCHECK)
        self.code.connect("activate", lambda _: self.login())
        self.actions("Проверить цель", self.login)
        self.show(self.port)
        self.port.select_region(0, -1)
        GLib.timeout_add_seconds(20 * 60, lambda: self.finish("expired"))

    def form(self, heading):
        if self.window.get_child():
            self.window.get_child().destroy()
        self.page = box(12, pad=26)
        self.window.add(self.page)
        bar = put(self.page, box(12, row=True))
        put(bar, brand(36))
        put(bar, label(heading, "title"))

    def info(self, text, css="body"):
        return put(self.page, label(text, css, wrap=True))

    def actions(self, name, callback):
        self.hint = put(self.page, status(""))
        row = put(self.page, box(10, row=True))
        self.back = put(row, button("Отмена", self.dismiss))
        self.next = put(row, button(name, callback, "primary"), True)

    def show(self, focus):
        self.window.show_all()
        self.window.present()
        focus.grab_focus()

    def keypress(self, _window, key):
        if key.keyval == Gdk.KEY_Escape:
            return self.dismiss()
        return False

    def notify(self, state, **data):
        send(sys.stdout.buffer, {"status": state, **data})

    def finish(self, state):
        if self.phase == "closed":
            return False
        self.phase = "closed"
        if self.broker:
            self.broker.close()
        if state:
            try:
                self.notify(state)
            except OSError:
                pass
        self.window.destroy()
        Gtk.main_quit()
        return False

    def dismiss(self, *_args):
        if self.phase == "preview":
            self.window.hide()
            self.phase = "ready"
            self.notify("cancel", nonce=self.nonce)
            self.nonce = self.proposal = None
        elif self.phase not in ("saving", "permit"):
            self.finish("closed")
        return True

    def login(self):
        if self.phase != "login":
            return
        port, code = self.port.get_text(), self.code.get_text()
        self.code.set_text("")
        if not re.fullmatch("[0-9]{1,5}", port) or not 0 < int(port) < 65536:
            self.hint.set_text("Укажите порт от 1 до 65535 и заново введите код.")
            return
        if not re.fullmatch("[A-Za-z0-9_-]{24}", code):
            self.hint.set_text("Нужен действующий одноразовый код из 24 символов.")
            return
        self.phase = "opening"
        self.hint.set_text("Проверка панели…")
        self.page.set_sensitive(False)
        try:
            self.broker = Child([str(HERE / "atrice-note")], self.reply,
                                lambda: self.finish("offline"))
            self.broker.send({"op": "open", "port": int(port), "code": code})
        except OSError:
            self.finish("offline")

    def select(self):
        if self.phase == "offer":
            self.phase = "selecting"
            self.page.set_sensitive(False)
            self.hint.set_text("Сверка экземпляра…")
            self.broker.send({"op": "select", "target": self.peer})

    def preview(self, alias):
        self.window.set_title("Передача названия · Atrice")
        self.form("Личная заметка")
        self.info("Проверьте получателя. В Bot останется одна строка. "
                  "Можно заменить название нейтральным псевдонимом.")
        self.info(describe(self.peer), "identity")
        put(self.page, label("Название для Bot", "caption"))
        self.alias = put(self.page, edit("Название для Bot", "До 60 символов", 60))
        self.alias.set_text(alias if suitable(alias) else "")
        self.alias.connect("changed", self.refresh)
        put(self.page, label("Будет сохранено", "caption"))
        self.preview_text = self.info("", "notice")
        self.actions("Сохранить заметку", self.confirm)
        self.refresh()
        self.show(self.alias)
        self.alias.select_region(0, -1)

    def refresh(self, *_args):
        alias = self.alias.get_text()
        ok = suitable(alias)
        self.next.set_sensitive(ok)
        self.preview_text.set_text("Проект: " + alias if ok else "—")
        self.hint.set_text("Без истории, сообщений и файлов." if ok else
                           "Начните с буквы или цифры. Допустимы пробелы и . _ ( ) + -")

    def confirm(self):
        if self.phase != "preview" or not suitable(self.alias.get_text()):
            return
        self.proposal = self.alias.get_text()
        self.phase = "permit"
        self.page.set_sensitive(False)
        self.hint.set_text("Проверка проекта и экземпляра…")
        self.notify("confirm", nonce=self.nonce)

    def host(self, msg):
        if self.phase == "ready" and msg == {"op": "check"}:
            self.phase = "checking"
            self.broker.send({"op": "check", "target": self.peer})
        elif (self.phase == "ready" and set(msg) == {"op", "nonce", "alias"}
              and msg["op"] == "preview" and re.fullmatch("[0-9a-f]{32}", msg["nonce"])
              and 0 < len(msg["alias"]) <= 60 and msg["alias"].isprintable()):
            self.nonce = msg["nonce"]
            self.phase = "preview"
            self.preview(msg["alias"])
        elif self.phase == "permit" and msg == {"op": "permit", "nonce": self.nonce}:
            self.phase = "saving"
            self.broker.send({"op": "save", "target": self.peer, "label": self.proposal})
            self.proposal = self.nonce = None
        else:
            return self.finish("stale")
        return True

    def reply(self, msg):
        state = msg.get("status")
        if self.phase == "opening" and state == "offer":
            self.peer = target(msg["target"])
            if self.peer["port"] != int(self.port.get_text()):
                return self.finish("stale")
            self.phase = "offer"
            self.form("Сверьте экземпляр")
            self.info(describe(self.peer), "identity")
            self.info("Подключение разрешит предложить заметку. "
                      "Для каждой записи потребуется отдельное согласие. "
                      "В открытом окне Bot цель выбирается независимо.")
            self.actions("Выбрать экземпляр", self.select)
            self.show(self.back)
        elif self.phase in ("selecting", "checking") and state == "ready":
            self.window.hide()
            if self.phase == "selecting":
                self.notify("ready", target=self.peer)
            else:
                self.notify("ready")
            self.phase = "ready"
        elif self.phase == "saving" and state == "saved":
            self.window.hide()
            self.alias.set_text("")
            self.phase = "ready"
            self.notify("saved")
        elif state in ("denied", "offline", "unknown", "incompatible", "stale"):
            return self.finish(state)
        else:
            return self.finish("incompatible")
        return True


if __name__ == "__main__":
    resource.setrlimit(resource.RLIMIT_CORE, (0, 0))
    theme()
    app = Share()
    Gtk.main()
