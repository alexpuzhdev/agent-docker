"""GTK 3 Desktop workspace. The view receives local ports, never shell commands."""

from dataclasses import replace
from functools import lru_cache
import time
from typing import Callable, Protocol

from desk_model import Bot, Fragment, Notebook, Phase, Tasks, Terminal, can_submit
from desk_view import PHASE, changes, gauge, review_text
from notebook import Invalid, MAX_TEXT
from widgets import (Gdk, GLib, Gtk, HERE, Pango, box, brand, button, edit, label, put,
                     scrolled, status, style)

PAGES = ("Чат", "Изменения", "Результат", "Терминал")


class TerminalPane(Terminal, Protocol):
    widget: Gtk.Widget
    term: Gtk.Widget | None

    def selection(self) -> str: ...


def window_size():
    display = Gdk.Display.get_default()
    monitor = display.get_primary_monitor() or display.get_monitor(0)
    area = monitor.get_workarea()
    return min(1310, area.width - 24), min(825, area.height - 70)


@lru_cache(maxsize=1)
def theme():
    css = Gtk.CssProvider()
    css.load_from_path(str(HERE / "desk.css"))
    Gtk.StyleContext.add_provider_for_screen(Gdk.Screen.get_default(), css,
                                            Gtk.STYLE_PROVIDER_PRIORITY_APPLICATION)


def clear(parent):
    for child in parent.get_children():
        child.destroy()


def compact(text, css="body"):
    item = label(text, css)
    item.set_max_width_chars(1)
    item.set_ellipsize(Pango.EllipsizeMode.END)
    item.set_tooltip_text(text)
    return item


def icon(name, size=16):
    item = Gtk.Image.new_from_icon_name(name + "-symbolic", Gtk.IconSize.MENU)
    item.set_pixel_size(size)
    return item


def action(name, fn, css="ghost", hint=None, symbol=None, *, modal=False):
    def invoke():
        if not modal:
            return fn()
        # Let the AT-SPI action finish before entering a nested GTK dialog loop.
        # A scope change destroys the old button and cancels its pending action.
        def show():
            if item.get_mapped() and item.get_sensitive():
                fn()
            return False
        GLib.idle_add(show)

    item = button(name, invoke, css, hint)
    if symbol:
        item.set_image(icon(symbol))
        item.set_always_show_image(True)
    return item


def selectable(text, css="body"):
    item = label(text, css, wrap=True)
    item.set_selectable(True)
    return item


def line(parent, title, value, css="body"):
    row = put(parent, box(10, row=True))
    put(row, label(title, "muted"))
    end = put(row, compact(value, css), True)
    end.set_xalign(1)
    return end


def dialog(parent, title, accept, explanation, preview=None):
    dlg = Gtk.Dialog(title=title, transient_for=parent, modal=True, destroy_with_parent=True)
    dlg.set_default_size(660, -1)
    cancel = dlg.add_button("Отмена", Gtk.ResponseType.CANCEL)
    style(dlg.add_button(accept, Gtk.ResponseType.OK), "primary")
    body = box(12, pad=20)
    dlg.get_content_area().add(body)
    put(body, label(title, "title", wrap=True))
    put(body, label(explanation, wrap=True))
    if preview is not None:
        # The shared label disables Pango's automatic hyphens. A visually
        # inserted dash in a SHA, path or selected fragment changes its meaning.
        text = selectable(preview, "identity")
        text.set_valign(Gtk.Align.START)
        put(body, scrolled(text, 180), True)
    dlg.show_all()
    cancel.grab_focus()
    ok = dlg.run() == Gtk.ResponseType.OK
    dlg.destroy()
    return ok


class Workspace:
    """One view instance per profile. An absent port means no corresponding action."""

    def __init__(self, window, source: Notebook, *, tasks: Tasks | None = None,
                 bot: Bot | None = None, back=None, new_project=None,
                 terminal: Callable[[Callable[[str], None]], TerminalPane] | None = None):
        self.window, self.source, self.tasks, self.bot = window, source, tasks, bot
        self.back, self.new_project = back, new_project
        self.demo = tasks is not None
        self.page = 0
        self.file_index = 0
        self.show_file = self.bot_open = self.loading = False
        self.bot_drafts = {}
        self.timer = self.tick = None
        self.terminal = terminal(self._pty_status) if terminal else None
        self.state = source.read()
        self.widget = box(row=True, css="desk")
        self.nav = put(self.widget, box(css="rail"))
        self.nav.set_size_request(242, -1)
        self.center = put(self.widget, box(css="canvas"), True)
        self.side = put(self.widget, box(css="inspector"))
        self.side.set_size_request(267, -1)
        self._navigation()
        self._header()
        self._pages()
        self._side()
        self.widget.show_all()
        self.compact = None
        self.allocation = self.window.connect("size-allocate", self._resize)
        self.tick = GLib.timeout_add_seconds(3, self._refresh_status) if self.demo else None
        self.render()
        self.focus()

    def _resize(self, _window, geometry):
        small = geometry.width < 1090
        if small != self.compact:
            self.compact = small
            self.side.set_visible(not small or self.bot_open)
            self.nav.set_visible(not small or not self.bot_open)

    def toggle_nav(self):
        if self.compact and not self.nav.get_visible():
            self.side.hide()
            self.bot_open = False
            self._show_side()
        self.nav.set_visible(not self.nav.get_visible())

    def _navigation(self):
        main = put(self.nav, box(14, pad=14), True)
        logo = put(main, box(10, row=True, css="brandbar"))
        put(logo, brand(35))
        put(logo, label("Atrice", "wordmark"), True)
        put(logo, label("ДЕМО" if self.demo else "A26", "environment"))
        self.search = put(main, edit("Поиск чатов", "Найти чат", 60))
        self.search.set_icon_from_icon_name(Gtk.EntryIconPosition.PRIMARY, "edit-find-symbolic")
        self.search.connect("changed", lambda *_: self._nav_rows())
        for title, callback, key in (("ПРОЕКТЫ", self.new_project, "projects"),
                                     ("ЧАТЫ", self.source.new_chat, "chats")):
            head = put(main, box(5, row=True))
            put(head, label(title, "section"), True)
            if callback:
                name = "Новый проект" if key == "projects" else "Новый чат"
                plus = put(head, action("+", lambda n=name, f=callback: self.create(n, f), "plus", name, modal=True))
                plus.get_accessible().set_name(name)
            group = box(3)
            group.get_accessible().set_name(title.capitalize())
            setattr(self, key, group)
            area = put(main, scrolled(group, 66), key == "chats")
            if key == "projects":
                area.set_max_content_height(144)
                area.set_propagate_natural_height(True)
                self.tree_area = put(main, box(6))
        put(main, action("Клавиши    F1", self.help, "rail-action", symbol="input-keyboard", modal=True))
        if self.back:
            put(main, action("К черновикам", self.back, "rail-action", symbol="go-previous"))
        else:
            put(main, label("Только учебные данные", "rail-muted", center=True))

    def _nav_rows(self):
        state = self.state
        query = self.search.get_text().strip().casefold()

        def row(parent, name, scope, symbol, selected, count=None):
            btn = Gtk.Button()
            btn.get_accessible().set_name(name)
            btn.set_tooltip_text(name)
            btn.connect("clicked", lambda _: self.select(scope))
            content = box(9, row=True)
            put(content, icon(symbol))
            put(content, compact(name, "rail-text"), True)
            if count is not None:
                put(content, label(str(count), "rail-muted"))
            btn.add(content)
            put(parent, style(btn, "chosen" if selected else "entry-row"))

        clear(self.projects)
        clear(self.chats)
        for project in state.projects:
            selected = project.key == state.current.scope.project
            row(self.projects, project.name, project.selected, "folder", selected, len(project.chats))
            if selected:
                for chat in project.chats:
                    if query in chat.name.casefold():
                        row(self.chats, chat.name, chat.scope, "mail-message-new",
                            state.current.scope == chat.scope)
        if not self.chats.get_children():
            put(self.chats, label("Чаты не найдены", "rail-muted"))
        self.projects.show_all()
        self.chats.show_all()

    def _header(self):
        header = put(self.center, box(10, row=True, css="desk-head"))
        menu = put(header, action("", self.toggle_nav, hint="Проекты и чаты", symbol="sidebar-show"))
        menu.get_accessible().set_name("Проекты и чаты")
        title = put(header, box(4), True)
        self.path = put(title, compact("", "muted"))
        self.heading = put(title, compact("", "title"))
        self.summary = put(header, action("Сводка", lambda: self.toggle_side(False), "outline"))
        self.bot_button = put(header, action("AtriceBot", lambda: self.toggle_side(True), "outline"))
        for item in (self.summary, self.bot_button):
            item.set_valign(Gtk.Align.CENTER)
        strip = put(self.center, box(4, row=True, css="tabs"))
        self.tabs = []
        for i, name in enumerate(PAGES):
            self.tabs.append(put(strip, action(name, lambda i=i: self.show_page(i), "tab")))
        put(strip, Gtk.Label(), True)
        self.reload = put(strip, action("", self.refresh, hint="Обновить снимок  ·  F5", symbol="view-refresh"))
        self.reload.get_accessible().set_name("Обновить снимок")

    def _pages(self):
        self.pages = put(self.center, Gtk.Stack(homogeneous=False), True)
        page = box(6)
        self.pages.add_named(page, "0")
        self.messages = box(16, pad=22)
        self.transcript = put(page, scrolled(self.messages, 88), True)
        self.compose = put(page, box(8, css="compose"))
        area = put(self.compose, Gtk.Overlay())
        self.editor = Gtk.TextView(wrap_mode=Gtk.WrapMode.WORD_CHAR, accepts_tab=False)
        self.editor.get_accessible().set_name("Текст запроса")
        self.buffer = self.editor.get_buffer()
        self.buffer.connect("changed", self._edited)
        area.add(scrolled(self.editor, 62))
        self.hint = label("Введите учебный запрос…" if self.demo else "Напишите локальное сообщение…", "muted")
        self.hint.set_valign(Gtk.Align.START)
        self.hint.set_no_show_all(True)
        area.add_overlay(self.hint)
        area.set_overlay_pass_through(self.hint, True)
        bar = put(self.compose, box(8, row=True))
        self.count = put(bar, compact("", "muted"), True)
        self.save = put(bar, action("Сохранить", self.save_note, "outline", "Добавить в локальную историю"))
        self.send = put(bar, action("Отправить", self.submit, "primary", "Учебная задача  ·  Ctrl+Enter",
                                    "go-next"))
        self.diff = box(10, pad=18)
        self.pages.add_named(self.diff, "1")
        self.result = box(14, pad=20)
        self.pages.add_named(scrolled(self.result, 140), "2")
        self.console = box(12, pad=16)
        self.pages.add_named(self.console, "3")
        self._terminal_page()
        self.notice = put(self.center, status(""))
        style(self.notice, "footnote")

    def _side(self):
        self.inspector = put(self.side, Gtk.Stack(homogeneous=False), True)
        self.summary_area = box(14, pad=17)
        self.inspector.add_named(scrolled(self.summary_area, 100), "summary")
        self.bot_area = box(12, pad=17)
        self.inspector.add_named(scrolled(self.bot_area, 100), "bot")

    def _terminal_page(self):
        bar = put(self.console, box(9, row=True))
        self.pty_status = put(bar, compact("Клиент отключён", "caption"), True)
        self.attach_button = put(bar, action("Подключить", self.attach, "primary"))
        self.detach_button = put(bar, action("Отсоединить", self.detach, "outline"))
        self.detach_button.set_sensitive(False)
        if self.terminal:
            put(self.console, self.terminal.widget, True)
            style(self.terminal.widget, "console")
            hint = ("Только четыре учебные сессии. Ввод не исполняется. "
                    "Ctrl+Shift+C / V для копирования и вставки. Отсоединение сохраняет задачу.")
        else:
            self.attach_button.set_sensitive(False)
            hint = ("Нужен системный пакет gir1.2-vte-2.91." if self.demo
                    else "Недоступно до A30/A33. Команда open может создать сессию и здесь не вызывается.")
        put(self.console, label(hint, "muted", wrap=True))

    def _pty_status(self, text):
        self.pty_status.set_text(text)
        self.pty_status.set_tooltip_text(text)
        active = self.terminal.term is not None
        self.attach_button.set_sensitive(not active)
        self.detach_button.set_sensitive(active)

    def attach(self):
        if self.terminal:
            self.run(lambda: self.terminal.attach(self.state.session), redraw=False)

    def detach(self):
        if self.terminal:
            self.terminal.detach()

    def _show_side(self):
        self.inspector.set_visible_child_name("bot" if self.bot_open else "summary")
        self.bot_button.set_label("Скрыть Bot" if self.bot_open else "AtriceBot")
        if self.bot_open:
            self._bot()
        else:
            self._status()

    def toggle_side(self, bot):
        visible = self.side.get_visible() and self.bot_open == bot
        self.bot_open = bot and not visible
        self.side.set_visible(not visible or (bot and not self.compact))
        if self.compact:
            self.nav.set_visible(not self.side.get_visible())
        self._show_side()

    def show_page(self, index):
        self.page = index
        self.pages.set_visible_child_name(str(index))
        for i, tab in enumerate(self.tabs):
            context = tab.get_style_context()
            (context.add_class if i == index else context.remove_class)("current")
        if index == 1:
            self._diff()
        elif index == 2:
            self._result()
        self.focus()

    def render(self):
        state = self.state
        scope = state.current.scope
        project = next(p for p in state.projects if p.key == scope.project)
        suffix = state.tree.alias if state.tree else "Локальный архив"
        crumb = f"{project.name}   /   {suffix}"
        for item, text in ((self.path, crumb), (self.heading, state.current.name)):
            item.set_text(text)
            item.set_tooltip_text(text)
        self._nav_rows()
        clear(self.tree_area)
        if state.tree:
            put(self.tree_area, label("РАБОЧЕЕ ДЕРЕВО", "section"))
            put(self.tree_area, action(f"{state.tree.alias}   ·   {state.tree.base[:8]}",
                                       self.tree_info, "tree", "Происхождение и границы рабочего дерева",
                                       "folder-open", modal=True))
        else:
            put(self.tree_area, label("Дерево не подключено", "rail-muted", wrap=True))
        self.tree_area.show_all()
        self.loading = True
        self.buffer.set_text(state.draft)
        self.loading = False
        self._edited()
        self._messages()
        self._show_side()
        self.show_page(self.page)
        self._default_notice()

    def _default_notice(self):
        if not self.demo:
            text = "Локальный архив A26. Запуск агента и сеть недоступны."
        elif not self.state.snapshot:
            text = "Учебные файлы недоступны. Проверьте владельца, содержимое и ссылки."
        elif self.state.blocked_by:
            text = f"Дерево занято в чате «{self.state.blocked_by}». Черновики доступны."
        else:
            text = "Учебный режим. Без модели, сети и настоящих ВМ."
        self.notice.set_text(text)

    def _messages(self, offset=0):
        clear(self.messages)
        self.texts = []
        messages = self.state.messages
        start = max(0, len(messages) - offset - 25)
        if start:
            put(self.messages, action("Раньше", lambda: self._messages(offset + 25)))
        if not messages:
            put(self.messages, label("Начните новый чат", "subhead"))
            put(self.messages, label("Текст остаётся в этом чате. Enter добавляет новую строку.",
                                     "muted", wrap=True))
        for msg in messages[start:len(messages) - offset]:
            row = put(self.messages, box(12, row=True))
            own = msg.author == "Вы"
            badge = put(row, label("В" if own else msg.author[0], "user" if own else "agent", center=True))
            badge.set_valign(Gtk.Align.START)
            badge.set_size_request(30, 30)
            body = put(row, box(6), True)
            heading = put(body, box(10, row=True))
            put(heading, label(msg.author, "author"))
            put(heading, label(msg.at, "time"))
            self.texts.append(put(body, selectable(msg.text, "message")))
        if offset:
            put(self.messages, action("Позже", lambda: self._messages(offset - 25)))
        elif self.state.task and self.state.task.phase in (Phase.REVIEW, Phase.APPROVED):
            card = put(self.messages, box(10, css="proposal"))
            bar = put(card, box(7, row=True))
            put(bar, label("Изменения", "subhead"), True)
            put(bar, action("Открыть diff", lambda: self.show_page(1), "outline"))
            for file in self.state.snapshot.files:
                added, removed = changes(file.patch)
                line(card, file.name, f"+{added}  −{removed}", "code")
        self.messages.show_all()
        adj = self.transcript.get_vadjustment()
        GLib.idle_add(lambda: adj.set_value(adj.get_upper()) if not offset else adj.set_value(0))

    def _status(self):
        clear(self.summary_area)
        side = self.summary_area
        state = self.state
        head = put(side, box(6, row=True))
        put(head, label("Состояние", "subhead"), True)
        put(head, label("СТЕНД" if self.demo else "ЛОКАЛЬНО", "tag"))
        if not state.tree:
            put(side, label("Агент не подключён", "caption"))
            put(side, label("Текущая версия сохраняет только локальные сообщения. "
                            "Управление задачами требует A30–A33.", "muted", wrap=True))
        else:
            put(side, label(state.tree.executor, "agent-title"))
            phase = state.task.phase if state.task else None
            title = PHASE.get(phase, "Нет активной задачи")
            put(side, label(title, "phase" if phase in (Phase.REVIEW, Phase.CANCEL_REQUESTED)
                            else "caption", wrap=True))
            self._controls(side, phase)
            line(side, "Дерево", state.tree.alias, "code")
            line(side, "База", state.tree.base[:12], "code").set_tooltip_text(state.tree.base)
            put(side, compact(state.session.session_id + f"  ·  g{state.session.generation}", "muted"))
        put(side, Gtk.Separator())
        self.meters = put(side, box(14))
        self._meters()
        put(side, Gtk.Separator())
        put(side, label("Подключения", "caption"))
        connections = ("Hub, Gateway и Bot не подключены. Доступны учебные примеры." if self.demo
                       else "Hub, Gateway и Bot не подключены. Локальный архив доступен.")
        put(side, label(connections, "muted", wrap=True))
        side.show_all()

    def _refresh_status(self):
        # The demo reads only two bounded, declared files. No directory scan or
        # transport I/O. Preserve the current editor, focus and PTY on a change.
        try:
            fresh = self.source.read()
        except (Invalid, OSError):
            self.notice.set_text("Снимок недоступен. Проверьте локальный архив.")
            return True
        if fresh.snapshot != self.state.snapshot or fresh.task != self.state.task:
            self.state = fresh
            self._edited()
            self._messages()
            if self.page == 1:
                self._diff()
            elif self.page == 2:
                self._result()
            if not self.bot_open:
                self._status()
            self._default_notice()
        elif not self.bot_open:
            self._meters()
        return True

    def _meters(self):
        clear(self.meters)
        for row in self.state.metrics:
            metric = gauge(row, int(time.time()))
            group = put(self.meters, box(6))
            line(group, row.label, metric.value, "old" if metric.stale else "caption")
            if metric.fraction is not None:
                put(group, Gtk.ProgressBar(fraction=metric.fraction))
            put(group, label(metric.detail, "source", wrap=True))
        self.meters.show_all()

    def _controls(self, area, phase):
        if phase == Phase.REVIEW:
            put(area, action("Проверить изменения", lambda: self.show_page(1), "primary"))
        elif phase in (Phase.CANCEL_REQUESTED, Phase.RUNNING):
            key = self.state.task.review
            put(area, action("Ответ стенда", lambda: self.run(lambda: self.tasks.collect(key)), "primary"))
            if phase == Phase.RUNNING:
                put(area, action("Запросить отмену", lambda: self.run(lambda: self.tasks.cancel(key)), "danger"))
        elif phase == Phase.APPROVED:
            put(area, action("Сводка передачи…", self.handoff, "primary", modal=True))
            key = self.state.task.review
            put(area, action("Отозвать согласие", lambda: self.run(lambda: self.tasks.revoke(key)), "danger"))
        elif phase == Phase.STALE:
            put(area, label("Старое согласие недействительно. Запросите новую проверку.",
                            "old", wrap=True))

    def tree_info(self):
        tree = self.state.tree
        if not tree:
            return
        dialog(self.window, "Рабочее дерево", "Понятно",
               "Только два объявленных учебных файла. Каталог owner хранит отдельные правки. "
               "Worktree не изолирует секреты. Автоочистки, переноса в Git и выдачи гостю нет.",
               f"{tree.alias}  ·  {tree.executor}\nБаза Git  {tree.base}\n\n"
               f"Дерево задачи\n{tree.location}\n\n"
               "Незарегистрированные файлы остаются на диске после закрытия.")

    def _diff(self):
        clear(self.diff)
        self.code = None
        state = self.state
        if not state.snapshot:
            put(self.diff, label("Нет доступного снимка", "subhead"))
            put(self.diff, label("Без проверяемых данных одобрение и передача закрыты.",
                                 "muted", wrap=True))
        else:
            title = put(self.diff, box(9, row=True))
            put(title, label("Файлы дерева", "subhead"), True)
            put(title, action("Смена вида", self.toggle_file, "outline")).set_label(
                "Показать diff" if self.show_file else "Открыть файл")
            names = put(self.diff, box(6, row=True))
            for i, file in enumerate(state.snapshot.files):
                text = file.name + ("  ·  новый" if file.untracked else "")
                put(names, action(text, lambda i=i: self.choose_file(i),
                                  "selected-file" if i == self.file_index else "outline"))
            file = state.snapshot.files[self.file_index]
            heading = put(self.diff, box(8, row=True))
            added, removed = changes(file.patch)
            put(heading, compact("База Git   " + state.tree.base[:12], "code"), True)
            put(heading, label(f"+{added}", "plus-count"))
            put(heading, label(f"−{removed}", "minus-count"))
            self.code = Gtk.TextView(editable=False, monospace=True, wrap_mode=Gtk.WrapMode.NONE,
                                     top_margin=12, bottom_margin=12, left_margin=14, right_margin=14)
            self.code.get_accessible().set_name("Файл" if self.show_file else "Построчный diff")
            buffer = self.code.get_buffer()
            if self.show_file:
                buffer.set_text(file.content)
            else:
                for key, fg, bg in (("+", "#096346", "#dcf6e8"), ("-", "#a22c45", "#ffe4ea"),
                                    ("@", "#5540ba", "#f0edff")):
                    buffer.create_tag(key, foreground=fg, paragraph_background=bg)
                for i, text in enumerate(file.patch.splitlines(True)):
                    if i >= 2 and text[0] in "+-@":
                        buffer.insert_with_tags_by_name(buffer.get_end_iter(), text, text[0])
                    else:
                        buffer.insert(buffer.get_end_iter(), text)
                if not file.patch:
                    buffer.set_text("Файл совпадает с базой.")
            scroller = put(self.diff, scrolled(self.code, 100), True)
            scroller.set_policy(Gtk.PolicyType.AUTOMATIC, Gtk.PolicyType.AUTOMATIC)
            put(self.diff, selectable("SHA-256 снимка   " + state.snapshot.digest, "identity"))
            if state.task and state.task.phase == Phase.REVIEW:
                bar = put(self.diff, box(8, row=True))
                put(bar, action("Результат", lambda: self.show_page(2), "outline"))
                put(bar, Gtk.Label(), True)
                put(bar, action("Отклонить", lambda: self.review(False), "danger"))
                put(bar, action("Одобрить SHA…", lambda: self.review(True), "primary", modal=True))
            else:
                text = PHASE[state.task.phase] if state.task else "В этом чате нет задачи"
                put(self.diff, label(text + " · Только просмотр дерева", "muted", wrap=True))
        self.diff.show_all()

    def choose_file(self, index):
        self.file_index = index
        self._diff()

    def toggle_file(self):
        self.show_file = not self.show_file
        self._diff()

    def _result(self):
        clear(self.result)
        area, task = self.result, self.state.task
        if not task:
            put(area, label("Нет результата задачи", "subhead"))
            put(area, label("Сообщения и черновики доступны на вкладке чата.", "muted", wrap=True))
        else:
            put(area, label(PHASE[task.phase], "title"))
            put(area, label("Учебная квитанция", "subhead"))
            put(area, selectable(review_text(task.review), "identity"))
            put(area, label("Проверки", "subhead"))
            if task.checks:
                put(area, label("Образец отчёта для исходного учебного снимка. "
                                "Код из дерева не исполнялся.", "muted", wrap=True))
                for check in task.checks:
                    line(area, check, "Пример · OK", "plus-count")
            else:
                put(area, label("Для этого состояния проверенного отчёта нет.", "muted", wrap=True))
            put(area, action("Сверить файлы и diff", lambda: self.show_page(1), "outline"))
            if task.phase == Phase.APPROVED:
                put(area, action("Сводка передачи…", self.handoff, "primary", modal=True))
        self.result.show_all()

    def review(self, approve):
        task = self.state.task
        if not self.tasks or not task or task.phase != Phase.REVIEW:
            return
        key = task.review
        if approve:
            if not dialog(self.window, "Подтвердить учебный снимок?", "Одобрить этот SHA",
                          "Сверьте оба файла и привязку задачи. Одобрение останется в стенде. "
                          "Git и рабочие копии не изменятся.", review_text(key)):
                return
            self.run(lambda: self.tasks.approve(key))
        else:
            self.run(lambda: self.tasks.reject(key))

    def handoff(self):
        key = self.state.task.review
        if dialog(self.window, "Подготовить сводку?", "Показать сводку",
                  "Сводка останется в окне. Отправка, копирование файлов, commit и push недоступны.",
                  review_text(key)):
            def show():
                fresh = self.tasks.handoff(key)
                dialog(self.window, "Сводка для ручной передачи", "Готово",
                       "Учебный снимок одобрен. Ничего не отправлено.", review_text(fresh))
            self.run(show)

    def _bot(self):
        clear(self.bot_area)
        area = self.bot_area
        put(area, label("AtriceBot", "title"))
        if self.bot is None:
            put(area, label("Чат недоступен до B54", "subhead", wrap=True))
            put(area, label("Отдельное приложение и передача названия по A26 доступны "
                            "в окне черновиков.", "muted", wrap=True))
        else:
            put(area, label("СТЕНД  ·  БЕЗ МОДЕЛИ", "tag"))
            put(area, compact(self.state.current.name, "caption"))
            session = self.state.session
            question = put(area, edit("Вопрос AtriceBot", "Спросить на стенде", 512))
            question.set_text(self.bot_drafts.get(session, ""))
            send = put(area, action("Задать вопрос", lambda: self.ask_bot(session, question), "primary"))

            def changed(entry):
                self.bot_drafts[session] = entry.get_text()
                send.set_sensitive(bool(entry.get_text().strip()))
            question.connect("changed", changed)
            changed(question)
            put(area, Gtk.Separator())
            put(area, label("Выделите фрагмент сообщения, файла или терминала. "
                            "Для каждого отрывка нужно отдельное согласие. "
                            "Отзыв или выход очищает историю панели.",
                            "muted", wrap=True))
            preview = put(area, action("Предпросмотр…", self.preview, "outline", modal=True))
            preview.set_focus_on_click(False)
            try:
                history = self.bot.history(self.state.session)
            except (OSError, Invalid):
                history = ()
                question.set_sensitive(False)
                send.set_sensitive(False)
                preview.set_sensitive(False)
                put(area, label("Панель недоступна.", "old"))
            put(area, action("Отозвать доступ", self.revoke_bot, "danger")).set_sensitive(bool(history))
            put(area, Gtk.Separator())
            if not history:
                put(area, label("История пуста.", "muted"))
            for item in reversed(history):
                put(area, label("Фрагмент" if item.from_selection else "Вопрос", "caption"))
                put(area, selectable(item.text, "proposal"))
                put(area, label(item.reply, "muted", wrap=True))
        put(area, action("Скрыть панель", lambda: self.toggle_side(True), "outline"))
        area.show_all()

    def _selection(self):
        if self.page == 3 and self.terminal:
            return self.terminal.selection()
        if self.page == 0:
            for item in self.texts:
                selected, start, end = item.get_selection_bounds()
                if selected:
                    return item.get_text()[start:end]
            source = self.buffer
        elif self.page == 1 and self.code:
            source = self.code.get_buffer()
        else:
            return ""
        bounds = source.get_selection_bounds()
        return source.get_text(*bounds, True) if bounds else ""

    def preview(self):
        def show():
            fragment = Fragment(self.state.session, self._selection())
            self.bot.preview(fragment)
            try:
                if dialog(self.window, "Передать один фрагмент?", "Разрешить один раз",
                          f"Получатель — учебная панель AtriceBot. Чат «{self.state.current.name}». "
                          "Передаётся только показанный текст.", fragment.text):
                    self.bot.allow_once(fragment)
            finally:
                self.bot.discard_preview()
            self._bot()
        self.run(show, redraw=False)

    def ask_bot(self, session, entry):
        def ask():
            self.bot.ask(session, entry.get_text())
            self.bot_drafts.pop(session, None)
            self._bot()
        self.run(ask, redraw=False)

    def revoke_bot(self):
        def forget():
            self.bot.revoke()
            self.bot_drafts.pop(self.state.session, None)
            self._bot()
        self.run(forget, redraw=False)

    def text(self):
        return self.buffer.get_text(*self.buffer.get_bounds(), True)

    def _edited(self, *_):
        if self.loading:
            return
        text = self.text()
        self.hint.set_visible(not text)
        size = len(text.encode())
        hint = "Ctrl+S"
        if can_submit(self.state):
            hint = "Ctrl+Enter"
        elif self.state.task and self.state.task.phase == Phase.REVIEW:
            hint = "Сначала проверьте изменения"
        self.count.set_text(f"{size} Б / 16 КиБ" if size else hint)
        valid = bool(text.strip()) and size <= MAX_TEXT
        self.save.set_sensitive(valid)
        self.send.set_sensitive(valid and bool(self.tasks) and can_submit(self.state))
        self.cancel_timer()
        if text != self.state.draft:
            self.timer = GLib.timeout_add(450, self.flush)

    def cancel_timer(self):
        if self.timer:
            GLib.source_remove(self.timer)
            self.timer = None

    def flush(self):
        self.timer = None
        self.persist()
        return False

    def persist(self):
        self.cancel_timer()
        if self.text() == self.state.draft:
            return True

        def update():
            self.source.edit(self.state.current.scope, self.text())
            self.state = replace(self.state, draft=self.text())
        return self.run(update, redraw=False)

    def run(self, fn, *, redraw=True, preserve=True):
        if redraw and preserve and not self.persist():
            return False
        try:
            if redraw:
                self.cancel_timer()
            fn()
            if redraw:
                self.state = self.source.read()
                self.render()
            return True
        except (Invalid, OSError) as exc:
            if redraw and preserve:
                try:
                    self.state = self.source.read()
                    self.render()
                except (Invalid, OSError):
                    pass
            self.notice.set_text(str(exc) if isinstance(exc, Invalid) else
                                 "Ошибка локального хранилища. Проверьте права и свободное место.")
            return False

    def refresh(self):
        if self.persist():
            self.run(lambda: None)

    def save_note(self):
        if self.save.get_sensitive():
            self.run(lambda: self.source.save(self.state.current.scope, self.text()), preserve=False)

    def submit(self):
        if self.send.get_sensitive():
            self.run(lambda: self.tasks.submit(self.state.session, self.text()), preserve=False)

    def select(self, scope):
        if scope == self.state.current.scope:
            self.show_page(0)
            return

        def change():
            self.source.select(scope, self.text())
            self._changed_scope()
        self.run(change, preserve=False)

    def _changed_scope(self):
        self.detach()
        self.search.set_text("")
        self.page = self.file_index = 0
        self.show_file = False
        # Hidden pages must not retain selectable text from another scope.
        clear(self.diff)
        clear(self.result)
        clear(self.bot_area)

    def create(self, name, fn):
        dlg = Gtk.Dialog(title=name, transient_for=self.window, modal=True, destroy_with_parent=True)
        dlg.add_button("Отмена", Gtk.ResponseType.CANCEL)
        style(dlg.add_button("Создать", Gtk.ResponseType.OK), "primary")
        field = edit("Название", name, 60)
        field.set_margin_top(16)
        field.set_margin_bottom(16)
        field.set_margin_start(16)
        field.set_margin_end(16)
        field.set_activates_default(True)
        dlg.set_default_size(360, -1)
        dlg.set_default_response(Gtk.ResponseType.OK)
        dlg.get_content_area().add(field)
        dlg.show_all()
        field.grab_focus()
        value = field.get_text().strip() if dlg.run() == Gtk.ResponseType.OK else None
        dlg.destroy()
        if value is not None:
            def create():
                fn(value, self.text())
                self._changed_scope()
            self.run(create, preserve=False)

    def focus(self):
        if self.page == 0:
            self.editor.grab_focus()
        elif self.page == 3 and self.terminal and self.terminal.term:
            self.terminal.term.grab_focus()
        else:
            self.tabs[self.page].grab_focus()

    def help(self):
        dialog(self.window, "Клавиши рабочей области", "Закрыть",
               "Ctrl+1…4   Чат, изменения, результат, терминал\n"
               "Ctrl+N   Новый чат\nCtrl+K   Поиск чатов\nCtrl+L   Перейти в редактор\n"
               "Ctrl+S   Сохранить сообщение локально\nCtrl+Enter   Отправить учебный запрос\n"
               "Ctrl+B   Показать или скрыть AtriceBot\nF5   Обновить снимок\n"
               "Ctrl+Q   Закрыть окно вне терминала\n\n"
               "В терминале клавиши получает клиент. Для выхода выберите другую вкладку.")

    def hotkeys(self, key):
        if self.terminal and self.terminal.term and self.terminal.term.is_focus():
            return False
        if key.keyval in (Gdk.KEY_F1, Gdk.KEY_F5):
            (self.help if key.keyval == Gdk.KEY_F1 else self.refresh)()
            return True
        if key.state & Gtk.accelerator_get_default_mod_mask() != Gdk.ModifierType.CONTROL_MASK:
            return False
        name = Gdk.keyval_name(key.keyval)
        keys = {"b": lambda: self.toggle_side(True), "l": lambda: self.show_page(0),
                "k": self.search.grab_focus, "n": lambda: self.create("Новый чат", self.source.new_chat),
                "q": self.window.close, "s": self.save_note, "Return": self.submit, "KP_Enter": self.submit}
        if name in ("1", "2", "3", "4"):
            self.show_page(int(name) - 1)
            return True
        if name not in keys:
            name = chr(Gdk.keyval_to_unicode(key.keyval)).translate(str.maketrans("илтйыд", "bknqsl"))
        if name in ("Return", "KP_Enter", "s") and (self.page != 0 or not self.editor.is_focus()):
            return False
        if name in keys:
            keys[name]()
            return True
        return False

    def close(self):
        if not self.persist():
            return False
        self.detach()
        if self.tick:
            GLib.source_remove(self.tick)
            self.tick = None
        self.window.disconnect(self.allocation)
        return True
