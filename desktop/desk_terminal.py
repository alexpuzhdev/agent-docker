"""GTK 3 VTE adapter. A fixture client is the only allowed child process."""

import os
import signal

import gi
from gi.repository import Gio

from desk_model import Session
from desk_pty import valid
from notebook import Invalid
from widgets import Gdk, GLib, Gtk, HERE, Pango

try:
    gi.require_version("Vte", "2.91")
    from gi.repository import Vte
except (ImportError, ValueError):
    Vte = None


def color(code):
    value = Gdk.RGBA()
    value.parse(code)
    return value


class DemoTerminal:
    """One PTY per visible attachment. No session creation or task mutation."""

    def __init__(self, changed):
        self.changed = changed
        self.term = self.session = self.pid = self.pending = self.handle = None
        self.widget = Gtk.Stack()
        self.closed = False
        self.widget.connect("destroy", self._destroyed)
        offline = Gtk.Label(label="Клиент отключён")
        offline.get_style_context().add_class("offline")
        self.widget.add_named(offline, "offline")
        # Keep the native terminal for the window lifetime. Replacing focused VTE
        # widgets while GTK is still dispatching focus events is unsafe.
        pane = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL)
        self.widget.add_named(pane, "attached")
        self.surface = term = Vte.Terminal()
        term.set_font(Pango.FontDescription("Monospace 11"))
        term.set_colors(color("#ebf0fb"), color("#192139"), [])
        term.set_scrollback_lines(2000)
        term.set_scroll_on_keystroke(True)
        term.set_scroll_on_output(False)
        term.set_allow_hyperlink(False)
        term.set_audible_bell(False)
        term.get_accessible().set_name("Учебный PTY")
        term.connect("key-press-event", self._keys)
        term.connect("child-exited", self._exited)
        pane.pack_start(term, True, True, 0)
        pane.pack_start(Gtk.Scrollbar(orientation=Gtk.Orientation.VERTICAL,
                                     adjustment=term.get_vadjustment()), False, True, 0)

    @staticmethod
    def supports(session: Session | None) -> bool:
        return bool(session and valid(session.session_id, session.generation)
                    and session.session_id == f"demo-{session.scope.project}-{session.scope.chat}")

    def attach(self, session: Session):
        if self.closed or self.term is not None:
            raise Invalid("Канал занят. Сначала отсоедините клиента.")
        if not self.supports(session):
            raise Invalid("У этой сессии нет учебного PTY.")
        self.session, self.term = session, self.surface
        self.widget.set_visible_child_name("attached")
        self.pending = Gio.Cancellable()
        self.changed("Подключение…")
        # No PATH lookup, startup shell, user env, user text, guest data or argv
        # supplied by the UI. The helper also validates ID and generation.
        argv = ["/usr/bin/python3", "-I", "-B", "-S", str(HERE / "desk_pty.py"),
                session.session_id, str(session.generation)]
        flags = GLib.SpawnFlags(Vte.SPAWN_NO_PARENT_ENVV | Vte.SPAWN_NO_SYSTEMD_SCOPE)
        try:
            self.term.spawn_async(Vte.PtyFlags.DEFAULT, "/", argv, ["LANG=C.UTF-8"], flags,
                                  None, None, 3000, self.pending, self._spawned, None)
        except (GLib.Error, TypeError, ValueError):
            self._reset()
            raise Invalid("Учебный клиент недоступен.") from None

    @staticmethod
    def _keys(term, event):
        mods = event.state & Gtk.accelerator_get_default_mod_mask()
        if mods == Gdk.ModifierType.CONTROL_MASK | Gdk.ModifierType.SHIFT_MASK:
            if event.keyval == Gdk.KEY_C:
                term.copy_clipboard_format(Vte.Format.TEXT)
                return True
            if event.keyval == Gdk.KEY_V:
                term.paste_clipboard()
                return True
        return False

    def _spawned(self, term, pid, error, _data):
        self.pending = None
        if error or pid <= 0 or term is None or self.closed:
            if self.term is not None:
                self._reset()
            return
        self.pid = pid
        try:
            self.handle = os.pidfd_open(pid)
        except OSError:
            self.handle = None
        if self.session is None:
            self.detach()
        else:
            self.changed("Подключён · только эхо")
            if term.get_mapped():
                term.grab_focus()

    def _destroyed(self, _widget):
        self.closed = True
        self._reset()

    def _exited(self, term, _status):
        if term is self.term:
            self._reset()

    def _reset(self):
        if self.handle is not None:
            os.close(self.handle)
        self.term = self.session = self.pid = self.pending = self.handle = None
        if self.closed:
            return
        self.widget.set_visible_child_name("offline")
        self.surface.reset(True, True)
        self.changed("Клиент отсоединён. Задача сохранена.")

    def selection(self):
        if not self.session or not self.term.get_has_selection():
            return ""
        return self.term.get_text_selected(Vte.Format.TEXT) or ""

    def detach(self):
        if self.term is None:
            return
        self.session = None
        self.widget.set_visible_child_name("offline")
        self.changed("Отсоединение…")
        if self.pending:
            self.pending.cancel()
        elif self.handle is not None:
            try:
                # The pidfd names only our disposable echo client, never a guest.
                signal.pidfd_send_signal(self.handle, signal.SIGHUP)
            except ProcessLookupError:
                pass
        elif self.pid:
            # Fallback for kernels without pidfds, specific to desk_pty.py.
            self.term.feed_child(b"\x04")
