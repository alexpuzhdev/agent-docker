"""Opt-in synthetic workspace, independent from the installed A26 notebook."""

from pathlib import Path
import resource
import sys

sys.path.insert(0, str(Path(__file__).resolve().parent))
from desk_demo import Demo
from desk_window import Workspace, theme
from widgets import Gdk, GLib, Gtk, theme as base_theme


def size(window):
    display = Gdk.Display.get_default()
    monitor = display.get_primary_monitor() or display.get_monitor(0)
    area = monitor.get_workarea()
    return min(1310, area.width - 24), min(825, area.height - 70)


def activate(app):
    if app.get_active_window():
        app.get_active_window().present()
        return
    base_theme()
    theme()
    try:
        demo = Demo()
    except (OSError, KeyError, TypeError, ValueError, RecursionError):
        app.failed = True
        error = Gtk.MessageDialog(message_type=Gtk.MessageType.ERROR, buttons=Gtk.ButtonsType.CLOSE,
                                  text="Не удалось открыть учебную область.")
        error.format_secondary_text("Проверьте Git, права, сохранность учебных файлов и другие сеансы. "
                                    "Существующие данные не заменяются.")
        error.run()
        error.destroy()
        return
    window = Gtk.ApplicationWindow(application=app, title="Atrice · Учебный стенд")
    window.set_default_size(*size(window))
    desk = Workspace(window, demo, tasks=demo, bot=demo.bot)
    window.add(desk.widget)
    window.connect("key-press-event", lambda _, event: desk.hotkeys(event))
    window.connect("delete-event", lambda *_: not desk.close())
    window.connect("destroy", lambda *_: demo.close())
    app.workspace = desk
    window.show_all()
    window.present()
    desk.focus()


def main():
    resource.setrlimit(resource.RLIMIT_CORE, (0, 0))
    GLib.set_application_name("Atrice · Учебный стенд")
    app = Gtk.Application(application_id="io.github.alexpuzhdev.Atrice.Demo")
    app.failed = False
    app.connect("activate", activate)
    code = app.run(["atrice-desktop-demo"])
    return 1 if app.failed else code


if __name__ == "__main__":
    sys.exit(2 if len(sys.argv) > 1 else main())
