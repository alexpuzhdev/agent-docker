"""An empty application activation and a distinct, opt-in label channel."""

from gi.repository import Gio

from consent import Consent, describe
from widgets import Child, GLib, HERE, box, button, label, put, scrolled, status

SERVICE = "io.github.alexpuzhdev.AtriceBot"


class Panel:
    def __init__(self, connection, project, busy):
        self.connection, self.project, self.busy = connection, project, busy
        self.child = None
        self.link = Consent()
        self.link.stop("closed")
        body = box(13, pad=18)
        self.widget = scrolled(body, 160)
        self.widget.set_size_request(287, -1)
        self.widget.get_style_context().add_class("side")
        put(body, label("AtriceBot", "title"))
        put(body, label("Диалоги и история открываются в отдельном приложении.", wrap=True))
        self.launch = put(body, button("Открыть AtriceBot", self.activate, hint="Ctrl+Shift+B"))
        self.activation = put(body, status("Окно выбирает свой сервис."))
        put(body, label("Получатель заметки", "subhead"))
        self.state = put(body, status(""))
        self.address = put(body, label("", "identity", wrap=True))
        self.attach = put(body, button("Выбрать экземпляр…", self.connect_panel, "primary"))
        self.share = put(body, button("Передать название…", self.propose, "primary"))
        self.refresh = put(body, button("Проверить связь", self.check))
        self.detach = put(body, button("Отключить", self.disconnect))
        put(body, label("Каждая передача требует вашего согласия. "
                        "Терминал и файлы проекта недоступны через панель.", "muted", wrap=True))
        body.show_all()
        for widget in (self.attach, self.share, self.refresh, self.detach, self.address):
            widget.set_no_show_all(True)
        self.draw()

    def activate(self):
        if not self.launch.get_sensitive():
            return
        self.launch.set_sensitive(False)
        self.activation.set_text("Открытие окна…")

        def done(bus, result):
            try:
                bus.call_finish(result)
                self.activation.set_text("Окно приняло запрос. Сервис проверьте в Bot.")
            except GLib.Error:
                self.activation.set_text("Окно Bot недоступно. Проверьте установку и сеанс D-Bus.")
            self.launch.set_sensitive(True)

        if not self.connection:
            self.activation.set_text("Нет пользовательской шины D-Bus.")
            self.launch.set_sensitive(True)
            return
        self.connection.call(SERVICE, "/" + SERVICE.replace(".", "/"),
                             "org.freedesktop.Application", "Activate",
                             GLib.Variant("(a{sv})", ({},)), GLib.VariantType.new("()"),
                             Gio.DBusCallFlags.NONE, 8000, None, done)

    def draw(self):
        phase, peer = self.link.phase, self.link.peer
        self.state.set_text(self.link.status)
        self.address.set_text(describe(peer) if peer else "")
        self.address.set_visible(bool(peer))
        self.attach.set_visible(phase == "stopped")
        self.detach.set_visible(phase != "stopped")
        self.detach.set_sensitive(phase != "saving")
        self.refresh.set_visible(bool(peer))
        self.refresh.set_sensitive(phase == "ready")
        self.share.set_visible(bool(peer))
        self.share.set_sensitive(phase == "ready" and self.project() is not None)
        self.busy(phase == "saving")

    def connect_panel(self):
        if not self.child:
            self.link = Consent()
            try:
                self.child = Child(["/usr/bin/python3", "-I", "-B", str(HERE / "share.py")],
                                   self.receive, lambda: self.disconnect("offline"), gui=True)
            except OSError:
                self.link.stop("offline")
            self.draw()

    def disconnect(self, reason="closed"):
        if self.child:
            self.child.close()
            self.child = None
        self.link.stop(reason)
        self.draw()

    def project_changed(self):
        self.link.project_changed()
        if self.link.phase == "stopped" and self.child:
            self.disconnect()
        self.draw()

    def receive(self, event):
        reply = self.link.receive(event, self.project())
        if self.link.phase == "stopped":
            self.child.close()
            self.child = None
        elif reply:
            self.child.send(reply)
        self.draw()
        return bool(self.child)

    def request(self, project):
        try:
            self.child.send(self.link.request(project))
            self.draw()
        except (ValueError, OSError):
            self.disconnect("offline")

    def propose(self):
        if self.project() is not None:
            self.request(self.project())

    def check(self):
        self.request(None)
