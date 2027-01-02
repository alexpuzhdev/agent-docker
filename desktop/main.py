"""Atrice Desktop — local drafts, explicit exports, no guest control."""

import resource
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from handoff import Handoff
from notebook import Invalid, Store
from panel import Panel
from widgets import (Gdk, GLib, Gtk, Pango, box, brand, button, edit, label, put,
                     scrolled, status, style, theme)

VERSION = "0.1.24"
APP_ID = "io.github.alexpuzhdev.Atrice"
NAMES = {"project": "Новый проект", "dialog": "Новый диалог",
         "rename_project": "Переименовать проект", "rename_dialog": "Переименовать диалог"}


def short(text, css="plain"):
    widget = label(text, css)
    widget.set_ellipsize(Pango.EllipsizeMode.END)
    widget.set_max_width_chars(1)
    widget.set_tooltip_text(text)
    return widget


def popup(parent, heading, accept):
    dlg = Gtk.Dialog(title=heading, transient_for=parent, modal=True, destroy_with_parent=True)
    dlg.set_default_size(480, -1)
    dlg.add_button("Отмена", Gtk.ResponseType.CANCEL)
    style(dlg.add_button(accept, Gtk.ResponseType.OK), "primary")
    body = box(13, pad=16)
    dlg.get_content_area().add(body)
    put(body, label(heading, "title"))
    return dlg, body


def confirm(parent, heading, text, accept, preview=None):
    dlg, page = popup(parent, heading, accept)
    put(page, label(text, wrap=True))
    if preview is not None:
        field = Gtk.TextView(editable=False, cursor_visible=True, wrap_mode=Gtk.WrapMode.WORD_CHAR)
        field.get_accessible().set_name("Текст черновика")
        field.get_buffer().set_text(preview)
        put(page, scrolled(field, 155), True)
    dlg.show_all()
    dlg.get_widget_for_response(Gtk.ResponseType.CANCEL).grab_focus()
    approved = dlg.run() == Gtk.ResponseType.OK
    dlg.destroy()
    return approved


def named(parent, action, value=""):
    dlg, page = popup(parent, NAMES[action], "Сохранить" if value else "Создать")
    if action == "project":
        put(page, label("Задайте название. Папки и подключения не нужны.", wrap=True))
    name = put(page, edit("Название", "Название", 60))
    name.set_text(value)
    name.set_activates_default(True)
    dlg.set_default_response(Gtk.ResponseType.OK)
    dlg.show_all()
    name.grab_focus()
    name.select_region(0, -1)
    result = name.get_text().strip() if dlg.run() == Gtk.ResponseType.OK else None
    dlg.destroy()
    return result


class Desktop:
    def __init__(self, app):
        self.store = Store()
        self.timer = None
        self.busy = False
        self.window = Gtk.ApplicationWindow(application=app, title="Atrice")
        display = Gdk.Display.get_default()
        monitor = display.get_primary_monitor() or display.get_monitor(0)
        area = monitor.get_workarea()
        self.window.set_default_size(min(1090, area.width - 20), min(716, area.height - 56))
        self.window.connect("delete-event", self.close)
        self.window.connect("key-press-event", self.hotkeys)
        self.workspace = None
        self.workspace_requested = app.start_workspace
        self.root = root = box(row=True)
        self.window.add(root)
        self.nav = put(root, box(css="nav"))
        self.nav.set_size_request(235, -1)
        self.navigation()
        center = put(root, box(), True)
        self.build_header(center)
        self.pages = put(center, Gtk.Stack(), True)
        self.create_welcome()
        self.create_editor()
        self.notice = put(center, status("Черновики хранятся на этом компьютере."))
        self.notice.set_margin_start(22)
        self.notice.set_margin_end(22)
        self.notice.set_margin_bottom(14)
        self.panel = Panel(app.get_dbus_connection(), self.project_name, self.in_flight)
        put(root, self.panel.widget)
        self.panel.widget.set_no_show_all(True)
        self.window.show_all()
        self.window.present()
        self.render()
        self.focus()

    def project_name(self):
        return self.store.project["name"] if self.store.project else None

    def in_flight(self, busy):
        self.busy = busy
        self.nav.set_sensitive(not busy)
        self.manage.set_sensitive(not busy and self.store.project is not None)

    def navigation(self):
        nav = put(self.nav, box(15, pad=17), True)
        bar = put(nav, box(10, row=True))
        put(bar, brand(40))
        put(bar, label("Atrice", "title"), True)
        put(bar, label(VERSION, "muted"))

        def section(text, name, shortcut, choose):
            row = put(nav, box(8, row=True))
            put(row, label(text, "eyebrow"), True)
            plus = put(row, button("+", lambda: self.create(name), "plus", NAMES[name] + "  " + shortcut))
            plus.get_accessible().set_name(NAMES[name])
            items = Gtk.ListBox()
            items.get_accessible().set_name(text.capitalize())
            items.connect("row-activated", lambda _, item: self.change(choose, item.get_index()))
            put(nav, scrolled(items, 75), True)
            return plus, items

        self.new_project, self.projects = section("ПРОЕКТЫ", "project", "Ctrl+Shift+N", "pick_project")
        self.new_dialog, self.dialogs = section("ДИАЛОГИ", "dialog", "Ctrl+N", "pick_dialog")
        put(nav, button("Клавиши  ·  F1", self.help))
        put(nav, label("Локальное хранилище", "muted", center=True))

    def build_header(self, center):
        bar = put(center, box(12, row=True, css="titlebar-area"))
        names = put(bar, box(3), True)
        self.crumb = put(names, short("", "caption"))
        self.heading = put(names, short("", "title"))
        self.manage = put(bar, Gtk.MenuButton(label="•••"))
        self.manage.get_accessible().set_name("Изменить проект или диалог")
        self.manage.set_tooltip_text("Переименование и удаление")
        menu = Gtk.Popover.new(self.manage)
        self.manage.set_popover(menu)
        options = box(6, pad=8)
        menu.add(options)

        def action(fn):
            menu.popdown()
            fn()

        put(options, button("Рабочая область", lambda: action(self.open_workspace)))
        for key in ("rename_project", "rename_dialog"):
            put(options, button(NAMES[key], lambda key=key: action(lambda: self.create(key))))
        put(options, button("Удалить диалог", lambda: action(lambda: self.remove(False)), "danger"))
        put(options, button("Удалить проект", lambda: action(lambda: self.remove(True)), "danger"))
        options.show_all()
        self.toggle = put(bar, button("AtriceBot", self.toggle_panel, hint="Панель Bot  ·  Ctrl+B"))

    def open_workspace(self):
        if self.busy or not self.store.project or self.workspace or not self.change("edit"):
            return
        from desk_local import Local
        from desk_window import Workspace, theme as desk_theme, window_size

        self.panel.disconnect()
        if self.panel.widget.get_visible():
            self.toggle_panel()
        desk_theme()
        local = Local(self.store)
        self.workspace = Workspace(self.window, local, back=self.back_to_notes, new_project=local.new_project)
        self.window.remove(self.root)
        self.window.add(self.workspace.widget)
        self.workspace_requested = False
        self.window.resize(*window_size())
        self.workspace.focus()

    def back_to_notes(self):
        if self.workspace.close():
            self.workspace.widget.destroy()
            self.workspace = None
            self.window.add(self.root)
            self.render()
            self.focus()

    def create_welcome(self):
        page = box(17, pad=20)
        page.set_valign(Gtk.Align.CENTER)
        self.pages.add_named(page, "welcome")
        put(page, brand(76))
        put(page, label("Первый проект", "hero", center=True))
        put(page, label("Соберите черновики по диалогам.\n"
                        "Передавайте в CLI только выбранное сообщение.",
                        "body", wrap=True, center=True))
        self.start = put(page, button("Создать проект", lambda: self.create("project"), "primary"))
        self.start.set_halign(Gtk.Align.CENTER)
        put(page, label("Ctrl+Shift+N", "muted", center=True))

    def create_editor(self):
        page = box(12)
        self.pages.add_named(page, "editor")
        self.cards = box(12, pad=20)
        self.history = put(page, scrolled(self.cards, 95), True)
        compose = put(page, box(9, css="composer"))
        compose.set_margin_start(20)
        compose.set_margin_end(20)
        self.editor = Gtk.TextView(wrap_mode=Gtk.WrapMode.WORD_CHAR, accepts_tab=False)
        self.editor.get_accessible().set_name("Сообщение")
        self.editor.set_left_margin(6)
        self.editor.set_right_margin(6)
        self.editor.set_top_margin(6)
        self.editor.set_bottom_margin(6)
        self.buffer = self.editor.get_buffer()
        self.buffer.connect("changed", self.edited)
        self.loading = False
        area = put(compose, Gtk.Overlay())
        area.add(scrolled(self.editor, 98))
        self.placeholder = label("Напишите сообщение…", "muted")
        self.placeholder.set_valign(Gtk.Align.START)
        self.placeholder.set_margin_top(7)
        self.placeholder.set_margin_start(6)
        self.placeholder.set_no_show_all(True)
        area.add_overlay(self.placeholder)
        area.set_overlay_pass_through(self.placeholder, True)
        actions = put(compose, box(9, row=True))
        self.count = put(actions, label("", "muted"), True)
        self.export = put(actions, button("В CLI…", self.handoff, hint="Подготовить черновик  ·  Ctrl+D"))
        self.save = put(actions, button("Сохранить  ·  Ctrl+Enter", lambda: self.change("save"), "primary"))

    def render(self):
        project, dialog = self.store.project, self.store.dialog
        self.crumb.set_text(self.project_name() or "Atrice Desktop")
        self.heading.set_text(dialog["name"] if dialog else "Рабочая область")
        for elem in (self.crumb, self.heading):
            elem.set_tooltip_text(elem.get_text())
        self.manage.set_sensitive(bool(project) and not self.busy)
        self.new_dialog.set_sensitive(bool(project))
        self.pages.set_visible_child_name("editor" if project else "welcome")
        for items, listing, active in (
            (self.projects, self.store.book["projects"], self.store.book["active"]),
            (self.dialogs, project["dialogs"] if project else [], project["active"] if project else -1),
        ):
            for row in items.get_children():
                row.destroy()
            for index, record in enumerate(listing):
                row = Gtk.ListBoxRow()
                row.add(short(record["name"]))
                row.get_accessible().set_name(record["name"])
                items.add(row)
                if index == active:
                    items.select_row(row)
            items.show_all()
        self.loading = True
        self.buffer.set_text(dialog["draft"] if dialog else "")
        self.loading = False
        self.edited()
        self.end = len(dialog["entries"]) if dialog else 0
        self.render_entries()
        self.panel.draw()

    def render_entries(self, offset=0):
        for child in self.cards.get_children():
            child.destroy()
        if self.end == 0:
            put(self.cards, label("Черновики диалога", "subhead"))
            put(self.cards, label("Введите сообщение внизу и нажмите Ctrl+Enter. "
                                  "Оно останется здесь до вашей следующей команды.", "muted", wrap=True))
        else:
            entries = self.store.dialog["entries"]
            start = max(0, self.end - offset - 25)
            if start:
                put(self.cards, button("Раньше", lambda: self.render_entries(offset + 25)))
            for i in range(start, self.end - offset):
                row = entries[i]
                card = put(self.cards, box(9, css="card"))
                head = put(card, box(6, row=True))
                put(head, label(f"№ {i+1}   ·   {row['at']}", "muted"), True)
                put(head, button("В редактор", lambda item=row: self.reuse(item["text"])))
                text = put(card, label(row["text"], wrap=True))
                text.set_selectable(True)
            if offset:
                put(self.cards, button("Позже", lambda: self.render_entries(offset - 25)))
        self.cards.show_all()
        adj = self.history.get_vadjustment()
        GLib.idle_add(lambda: adj.set_value(adj.get_upper()))

    def text(self):
        return self.buffer.get_text(*self.buffer.get_bounds(), True)

    def edited(self, *_args):
        if self.loading:
            return
        value = self.text()
        self.placeholder.set_visible(not value)
        self.count.set_text(f"{len(value.encode())} Б")
        self.export.set_sensitive(bool(value.strip()))
        self.save.set_sensitive(bool(value.strip()))
        self.cancel_timer()
        if self.store.dialog and value != self.store.dialog["draft"]:
            self.timer = GLib.timeout_add(750, self.persist)

    def cancel_timer(self):
        if self.timer:
            GLib.source_remove(self.timer)
            self.timer = None

    def persist(self):
        self.timer = None
        self.change("edit")
        return False

    def change(self, action, value=None):
        if self.busy and action not in ("edit", "save"):
            self.notice.set_text("Дождитесь квитанции Bot.")
            return False
        if action == "edit":
            self.cancel_timer()
        try:
            self.store.change(action, value, draft=self.text())
        except (Invalid, OSError) as err:
            self.notice.set_text(str(err) if isinstance(err, Invalid) else "Не удалось записать локальный архив.")
            for items, index in ((self.projects, self.store.book["active"]),
                                 (self.dialogs, self.store.project["active"] if self.store.project else -1)):
                items.select_row(items.get_row_at_index(index) if index >= 0 else None)
            return False
        if action.endswith("project"):
            self.panel.project_changed()
        if action != "edit":
            self.render()
            self.focus()
        self.notice.set_text("Сохранено на этом компьютере.")
        return True

    def create(self, kind):
        if self.busy or (kind != "project" and not self.store.project):
            return
        initial = ""
        if kind.startswith("rename"):
            initial = self.project_name() if kind.endswith("project") else self.store.dialog["name"]
        value = named(self.window, kind, initial)
        if value is not None and value != initial:
            if self.change(kind, value) and self.workspace_requested:
                self.open_workspace()

    def remove(self, project):
        name = self.project_name() if project else self.store.dialog["name"]
        if confirm(self.window, "Удалить проект?" if project else "Удалить диалог?",
                   f"«{name}» и все его локальные черновики будут удалены без восстановления.", "Удалить"):
            self.change("remove_project" if project else "remove_dialog")

    def reuse(self, value):
        if self.text() and not confirm(self.window, "Заменить текст в редакторе?",
                                       "Текущая незавершённая правка будет заменена.", "Заменить"):
            return
        self.buffer.set_text(value)
        self.editor.grab_focus()

    def handoff(self):
        if not self.store.project or not self.text().strip():
            return
        # Flush before entering GTK's nested dialog loop. Otherwise a fast
        # handoff can have its result overwritten by the pending autosave.
        if not self.change("edit"):
            return
        try:
            dlg, page = popup(self.window, "Черновик для CLI", "Проверить цель")
            put(page, label("Введите абсолютный путь к каталогу состояния одной ВМ. "
                            "Остановите редактирование её нового чата в терминале.", wrap=True))
            path = put(page, edit("Каталог ВМ", "/home/me/agent-docker/.v2-state/vm-01", 4096))
            path.set_activates_default(True)
            dlg.set_default_response(Gtk.ResponseType.OK)
            dlg.show_all()
            path.grab_focus()
            selected = path.get_text() if dlg.run() == Gtk.ResponseType.OK else None
            dlg.destroy()
            if selected is None:
                return
            candidate = Handoff(selected, self.text())
            try:
                if confirm(self.window, "Записать черновик?",
                           f"{self.project_name()}  /  {self.store.dialog['name']}\n{selected}\n\n"
                           "Только новый чат CLI. Перед отправкой откройте его в терминале.",
                           "Записать", candidate.text):
                    candidate.deliver()
                    self.notice.set_text("Готово. Проверьте новый чат в CLI. Отправки не было.")
            finally:
                candidate.close()
        except (Invalid, OSError) as err:
            self.notice.set_text(str(err) if isinstance(err, Invalid) else
                                 "Ошибка записи. Проверьте каталог, права, ссылки и черновик CLI.")

    def toggle_panel(self, force=False):
        show = force or not self.panel.widget.get_visible()
        self.panel.widget.set_visible(show)
        self.toggle.set_label("Скрыть Bot" if show else "AtriceBot")
        if show:
            self.panel.launch.grab_focus()
        else:
            self.focus()

    def launch_bot(self):
        self.toggle_panel(True)
        self.panel.activate()

    def focus(self):
        (self.editor if self.store.project else self.start).grab_focus()

    def help(self):
        dlg = Gtk.Dialog(title="Клавиатура · Atrice", transient_for=self.window, modal=True)
        dlg.add_button("Закрыть", Gtk.ResponseType.CLOSE)
        body = box(11, pad=18)
        dlg.get_content_area().add(body)
        put(body, label("Клавиатура", "title"))
        for keys, name in [("Ctrl+Shift+N", "Новый проект"), ("Ctrl+N", "Новый диалог"),
                           ("Ctrl+K / Ctrl+J", "Проекты / диалоги, Enter для выбора"),
                           ("Ctrl+L", "Перейти в редактор"), ("Ctrl+S", "Сохранить правку"),
                           ("Ctrl+Enter", "Добавить сообщение локально"),
                           ("Ctrl+D", "Подготовить черновик для CLI"),
                           ("Ctrl+B", "Показать или скрыть панель"),
                           ("Ctrl+Shift+B", "Открыть окно AtriceBot"),
                           ("Tab / Shift+Tab", "Вперёд / назад"), ("Ctrl+Q", "Закрыть Atrice")]:
            row = put(body, box(16, row=True))
            put(row, label(keys, "caption")).set_size_request(150, -1)
            put(row, label(name))
        dlg.show_all()
        dlg.run()
        dlg.destroy()

    def hotkeys(self, _window, key):
        if self.workspace:
            return self.workspace.hotkeys(key)
        mods = key.state & Gtk.accelerator_get_default_mod_mask()
        if key.keyval == Gdk.KEY_F1:
            self.help()
            return True
        ctrl = Gdk.ModifierType.CONTROL_MASK
        if mods not in (ctrl, ctrl | Gdk.ModifierType.SHIFT_MASK):
            return False
        keys = {
            "n": lambda: self.create("dialog"), "N": lambda: self.create("project"),
            "b": self.toggle_panel, "B": self.launch_bot, "q": self.window.close,
            "k": lambda: (self.projects.get_selected_row() or self.new_project).grab_focus(),
            "j": lambda: (self.dialogs.get_selected_row() or self.new_project).grab_focus(),
            "l": self.focus,
            "s": lambda: self.change("edit"), "d": self.handoff,
            "Return": lambda: self.change("save"), "KP_Enter": lambda: self.change("save"),
        }
        name = Gdk.keyval_name(key.keyval)
        if name not in keys:
            # Keep Ctrl shortcuts usable with the Russian keyboard layout.
            symbol = chr(Gdk.keyval_to_unicode(key.keyval))
            name = symbol.translate(str.maketrans("тТиИйлодыв", "nNbBqkjlsd"))
        fn = keys.get(name)
        if not fn:
            return False
        fn()
        return True

    def close(self, *_args):
        if self.workspace:
            if not self.workspace.close():
                return True
            self.store.close()
            return False
        if self.busy:
            self.notice.set_text("Дождитесь квитанции Bot перед выходом.")
            return True
        self.cancel_timer()
        if self.store.dialog and not self.change("edit"):
            if not confirm(self.window, "Закрыть без сохранения?", self.notice.get_text(), "Закрыть"):
                return True
        self.panel.disconnect()
        self.store.close()
        return False


def activate(app):
    if app.get_active_window():
        app.get_active_window().present()
        return
    theme()
    try:
        app.desktop = Desktop(app)
        if app.start_workspace:
            app.desktop.open_workspace()
    except (OSError, KeyError, TypeError, ValueError, RecursionError):
        error = Gtk.MessageDialog(message_type=Gtk.MessageType.ERROR, buttons=Gtk.ButtonsType.CLOSE,
                                  text="Не удалось открыть локальные проекты Atrice.")
        error.format_secondary_text("Проверьте права, целостность архива и другие запущенные сеансы.")
        error.run()
        error.destroy()


if __name__ == "__main__":
    if sys.argv[1:] == ["--version"]:
        print("Atrice Desktop", VERSION)
        sys.exit(0)
    if sys.argv[1:] == ["--demo"]:
        import desk_app
        sys.exit(desk_app.main())
    if sys.argv[1:] not in ([], ["--workspace"]):
        sys.exit(2)
    resource.setrlimit(resource.RLIMIT_CORE, (0, 0))
    GLib.set_application_name("Atrice")
    app = Gtk.Application(application_id=APP_ID)
    app.start_workspace = sys.argv[1:] == ["--workspace"]
    app.connect("activate", activate)
    sys.exit(app.run(["atrice-desktop"]))
