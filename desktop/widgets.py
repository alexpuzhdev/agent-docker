"""Small GTK 3 primitives shared by the two windows. No application state."""

import json
import os
from pathlib import Path
import subprocess

import gi

gi.require_version("Gtk", "3.0")
gi.require_version("Gdk", "3.0")
gi.require_version("GdkPixbuf", "2.0")
gi.require_version("Atk", "1.0")
from gi.repository import Atk, Gdk, GdkPixbuf, GLib, Gtk, Pango

from consent import decode

HERE = Path(__file__).resolve().parent


def style(widget, name):
    widget.get_style_context().add_class(name)
    return widget


def theme():
    css = Gtk.CssProvider()
    css.load_from_path(str(HERE / "atrice.css"))
    Gtk.StyleContext.add_provider_for_screen(
        Gdk.Screen.get_default(), css, Gtk.STYLE_PROVIDER_PRIORITY_APPLICATION)
    Gtk.Window.set_default_icon_from_file(str(HERE / "atrice.svg"))


def brand(size):
    pix = GdkPixbuf.Pixbuf.new_from_file_at_scale(str(HERE / "atrice.svg"), size, size, True)
    return Gtk.Image.new_from_pixbuf(pix)


def box(gap=0, *, row=False, pad=0, css="plain"):
    widget = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL if row else Gtk.Orientation.VERTICAL,
                     spacing=gap, margin=pad)
    return style(widget, css)


def put(parent, widget, expand=False):
    parent.pack_start(widget, expand, True, 0)
    return widget


def label(text, css="body", *, wrap=False, center=False):
    widget = Gtk.Label(label=text, xalign=0.5 if center else 0)
    if wrap:
        widget.set_line_wrap(True)
        widget.set_line_wrap_mode(Pango.WrapMode.WORD_CHAR)
        widget.set_max_width_chars(1)
        # Line breaks must never add an apparent '-' to an identifier or path.
        attrs = Pango.AttrList()
        attrs.insert(Pango.attr_insert_hyphens_new(False))
        widget.set_attributes(attrs)
    if center:
        widget.set_justify(Gtk.Justification.CENTER)
    return style(widget, css)


def status(text):
    widget = label(text, "statusline", wrap=True)
    widget.get_accessible().set_role(Atk.Role.STATUSBAR)
    return widget


def button(name, fn, css="normal", hint=None):
    widget = Gtk.Button(label=name)
    widget.connect("clicked", lambda _: fn())
    if hint:
        widget.set_tooltip_text(hint)
    return style(widget, css)


def scrolled(child, minimum):
    pane = Gtk.ScrolledWindow()
    pane.set_policy(Gtk.PolicyType.NEVER, Gtk.PolicyType.AUTOMATIC)
    pane.set_min_content_height(minimum)
    pane.add(child)
    return pane


def edit(name, placeholder, limit):
    field = Gtk.Entry(max_length=limit, placeholder_text=placeholder)
    field.get_accessible().set_name(name)
    return field


def watch(source, receive, lost):
    pending = bytearray()

    def read(fd, _flags):
        try:
            data = os.read(fd, 2048)
            if data:
                pending.extend(data)
                while b"\n" in pending:
                    end = pending.index(b"\n")
                    if end > 2048:
                        raise ValueError()
                    message = decode(pending[:end])
                    del pending[:end+1]
                    if not receive(message):
                        return False
                if len(pending) <= 2048:
                    return True
        except (OSError, ValueError, KeyError, TypeError, RecursionError):
            pass
        lost()
        return False

    return GLib.io_add_watch(source.fileno(), GLib.PRIORITY_DEFAULT,
                             GLib.IO_IN | GLib.IO_HUP | GLib.IO_ERR | GLib.IO_NVAL, read)


def send(stream, data):
    payload = json.dumps(data, ensure_ascii=False, separators=(",", ":")).encode() + b"\n"
    if len(payload) > 2048:
        raise ValueError()
    stream.write(payload)
    stream.flush()


def display_env():
    allowed = ("DISPLAY", "XAUTHORITY", "WAYLAND_DISPLAY", "XDG_RUNTIME_DIR",
               "DBUS_SESSION_BUS_ADDRESS", "HOME")
    return {**{k: os.environ[k] for k in allowed if k in os.environ},
            "GSETTINGS_BACKEND": "memory", "PATH": "/usr/bin:/bin", "LANG": "C.UTF-8"}


class Child:
    def __init__(self, args, on_reply, on_exit, *, gui=False):
        self.process = subprocess.Popen(
            args, cwd="/", close_fds=True, env=display_env() if gui else {},
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
        self.source = watch(self.process.stdout, on_reply, on_exit)

    def send(self, request):
        send(self.process.stdin, request)

    def close(self):
        if not self.source:
            return
        GLib.source_remove(self.source)
        self.source = None
        try:
            self.process.stdin.close()
        except BrokenPipeError:
            pass
        self.process.stdout.close()
        # EOF releases this session only. Do not block GTK waiting for HTTP logout.
        GLib.timeout_add(150, lambda: self.process.poll() is None)
