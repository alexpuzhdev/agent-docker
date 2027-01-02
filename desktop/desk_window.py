"""Conversation-first GTK workspace. No CLI parsing or guest commands."""

from dataclasses import replace
import time
from typing import Callable, Protocol

from desk_model import Bot, Fragment, Notebook, Phase, Tasks, Terminal, can_queue, can_submit
from desk_panes import Inspector
from desk_view import PHASE, changes, new_title, overview, prompt_hint, review_text, scope_status, timeline
from desk_widgets import (Column, action, clear, compact, dialog, icon, painted, selectable,
                          theme, tool)
from notebook import Invalid, MAX_TEXT
from widgets import Gdk, GLib, Gtk, Pango, box, brand, edit, label, put, scrolled, status, style


class TerminalPane(Terminal, Protocol):
    widget: Gtk.Widget
    term: Gtk.Widget | None

    def selection(self) -> str: ...


def window_size():
    display = Gdk.Display.get_default()
    monitor = display.get_primary_monitor() or display.get_monitor(0)
    area = monitor.get_workarea()
    return min(1450, area.width - 20), min(930, area.height - 58)


def visible(widget, show):
    """Do not let the outer Gtk.ApplicationWindow.show_all reopen a closed pane."""
    widget.set_no_show_all(True)
    widget.set_visible(show)


def focus_mapped(widget):
    """Gtk.Paned maps its newly shown child on the next allocation."""
    if widget.get_mapped():
        widget.grab_focus()
        return

    def mapped(item):
        item.disconnect(handler)
        item.grab_focus()

    handler = widget.connect("map", mapped)


def menu_button(title, fn, symbol, hint):
    item = action(title, fn, "flat", hint, symbol, size=15)
    item.set_focus_on_click(False)
    return item


class Workspace:
    def __init__(self, window, source: Notebook, *, tasks: Tasks | None = None,
                 bot: Bot | None = None, back=None, new_project=None,
                 terminal: Callable[[Callable[[str], None]], TerminalPane] | None = None):
        self.window, self.source, self.tasks, self.bot = window, source, tasks, bot
        self.back, self.new_project = back, new_project
        self.demo = tasks is not None
        self.dark = theme()
        self.loading = False
        self.bot_drafts = {}
        self.notes_only = set()
        self.folded = set()
        self.selected_fragment = None
        self.timer = self.tick = self.popover = None
        self.nav_wanted = True
        self.drawer_open = False
        self.inspector_size = self.drawer_size = None
        self.terminal = terminal(self._pty_status) if terminal else None
        self.state = source.read()
        self.widget = box(row=True, css="desk")
        self.nav = put(self.widget, box(css="rail"))
        self.nav.set_size_request(252, -1)
        self.stage = put(self.widget, box(), True)
        self._navigation()
        self._header()
        self.vertical = put(self.stage, Gtk.Paned(orientation=Gtk.Orientation.VERTICAL), True)
        self.split = Gtk.Paned(orientation=Gtk.Orientation.HORIZONTAL)
        self.vertical.pack1(self.split, True, False)
        self.center = box(css="canvas")
        self.center.set_size_request(440, -1)
        self.split.pack1(self.center, True, False)
        self.inspector = Inspector(self)
        self.split.pack2(self.inspector.widget, False, False)
        self.console = box(css="terminal-drawer")
        self.vertical.pack2(self.console, False, False)
        self._conversation()
        self._terminal_page()
        self.widget.show_all()
        visible(self.inspector.widget, False)
        visible(self.console, False)
        self.allocation = self.window.connect("size-allocate", self._resize)
        self.tick = GLib.timeout_add_seconds(3, self._refresh_status) if self.demo else None
        self.render()

    def _resize(self, _window, geometry):
        self._fit(geometry.width)

    def _fit(self, width=None):
        width = width or self.window.get_allocated_width()
        if width < 100:
            return
        show_nav = self.nav_wanted and (not self.inspector.kind or width >= 1390)
        if self.nav.get_visible() != show_nav:
            visible(self.nav, show_nav)
        available = width - (252 if show_nav else 0)
        painted(self.widget, "compact", available < 850)
        visible(self.head_project, available >= 775)
        visible(self.head_slash, available >= 775)

    def toggle_nav(self):
        if not self.nav.get_visible() and self.inspector.kind and self.window.get_allocated_width() < 1390:
            self.hide_pane()
            self.nav_wanted = True
        else:
            self.nav_wanted = not self.nav.get_visible()
        self._fit()

    def _navigation(self):
        top = put(self.nav, box(5, css="rail-top"))
        logo = put(top, box(9, row=True, css="brandbar"))
        put(logo, brand(23))
        put(logo, label("Atrice", "wordmark"), True)
        put(logo, tool("Скрыть проекты", self.toggle_nav, "sidebar", "Скрыть проекты  ·  Ctrl+Shift+L"))
        create = put(top, action("Новая задача", self.new_task, "new-task",
                                 "Новая задача  ·  Ctrl+N", "new", size=17))
        create.set_halign(Gtk.Align.FILL)
        self.search = put(top, edit("Поиск чатов", "Поиск по чатам", 60))
        self.search.set_icon_from_icon_name(Gtk.EntryIconPosition.PRIMARY, "edit-find-symbolic")
        self.search.set_tooltip_text("Поиск по всем проектам  ·  Ctrl+K")
        self.search.connect("changed", lambda *_: self._nav_rows())
        self.search.connect("activate", self._search_open)
        section = put(self.nav, box(5, row=True, css="rail-section"))
        put(section, label("Проекты", "note"), True)
        if self.new_project:
            put(section, tool("Новый проект", lambda: self.create("Новый проект", self.new_project),
                              "plus", size=15, modal=True))
        self.projects = box(6, css="project-list")
        put(self.nav, scrolled(self.projects, 85), True)
        bottom = put(self.nav, box(5, css="rail-bottom"))
        if self.back:
            put(bottom, action("К черновикам", self.back, "rail-action", symbol="back"))
        row = put(bottom, box(4, row=True))
        put(row, action("Клавиши", self.help, "rail-action", "Клавиши  ·  F1", "key", modal=True))
        put(row, Gtk.Label(), True)
        self.theme_button = put(row, tool("Сменить тему", self.toggle_theme,
                                          "sun" if self.dark else "moon", "Сменить тему  ·  Ctrl+Shift+D"))

    def _search_open(self, _entry):
        if self.matches:
            self.select(self.matches[0])

    def _nav_rows(self):
        query = self.search.get_text().strip().casefold()
        clear(self.projects)
        self.matches = []
        for project in self.state.projects:
            rows = [c for c in project.chats if query in c.name.casefold() or query in project.name.casefold()]
            if not rows:
                continue
            self.matches.extend(c.scope for c in rows)
            group = put(self.projects, box(2))
            head = put(group, box(0, row=True))
            folded = project.key in self.folded and not query
            put(head, tool("Развернуть " + project.name if folded else "Свернуть " + project.name,
                           lambda key=project.key: self._fold(key), "right" if folded else "down",
                           css="tiny", size=13))
            item = Gtk.Button()
            item.get_accessible().set_name(project.name)
            item.set_tooltip_text(project.name)
            item.connect("clicked", lambda _, scope=project.selected: self.select(scope))
            name = box(7, row=True)
            put(name, icon("folder", 15))
            put(name, compact(project.name, "project-name"), True)
            if project.agent:
                put(name, label(project.agent, "agent-name"))
            item.add(name)
            put(head, style(item, "project"), True)
            put(head, tool("Новый чат" if project.key == self.state.current.scope.project else
                           f"Новый чат в проекте {project.name}", lambda p=project: self.named_chat(p),
                           "plus", css="tiny", size=15, modal=True))
            if folded:
                continue
            for chat in rows:
                row = box(8, row=True)
                phase = chat.phase
                symbol, css = {
                    Phase.RUNNING: ("running", "live"), Phase.REVIEW: ("ring", "old"),
                    Phase.APPROVED: ("check", "added"), Phase.WAITING: ("waiting", "live"),
                    Phase.STALE: ("warn", "removed"), Phase.CANCEL_REQUESTED: ("waiting", "old"),
                }.get(phase, ("dot", "idle"))
                put(row, icon(symbol, 14, css))
                put(row, compact(chat.name, "chat-name"), True)
                btn = Gtk.Button()
                btn.get_accessible().set_name(chat.name)
                blurb = PHASE.get(phase, "Нет активной задачи")
                btn.get_accessible().set_description(blurb)
                btn.set_tooltip_text(f"{chat.name}\n{blurb}")
                btn.connect("clicked", lambda _, scope=chat.scope: self.select(scope))
                btn.add(row)
                put(group, style(btn, "chat-row"))
                painted(btn, "chosen", chat.scope == self.state.current.scope)
        if not self.matches:
            put(self.projects, label("Совпадений нет", "muted", center=True))
        self.projects.show_all()

    def _fold(self, key):
        if key in self.folded:
            self.folded.remove(key)
        else:
            self.folded.add(key)
        self._nav_rows()

    def _header(self):
        bar = put(self.stage, box(5, row=True, css="desk-head"))
        self.open_nav = put(bar, tool("Проекты и чаты", self.toggle_nav, "sidebar",
                                      "Проекты и чаты  ·  Ctrl+Shift+L"))
        self.nav.connect("notify::visible", lambda *_: visible(self.open_nav, not self.nav.get_visible()))
        visible(self.open_nav, False)
        self.head_project = put(bar, label("", "muted"))
        self.head_project.set_max_width_chars(18)
        self.head_project.set_ellipsize(Pango.EllipsizeMode.END)
        self.head_slash = put(bar, label("/", "faded"))
        self.heading = put(bar, compact("", "heading"))
        self.heading.set_max_width_chars(48)
        put(bar, tool("Переименовать чат", self.rename_chat, "new", "Переименовать  ·  F2",
                      css="tiny", size=14, modal=True))
        put(bar, Gtk.Label(), True)
        self.phase_label = put(bar, label("", "phase"))
        put(bar, label("Демо" if self.demo else "A26", "demo-tag"))
        self.diff_button = Gtk.Button()
        self.diff_button.connect("clicked", lambda *_: self.toggle_pane("changes"))
        self.diff_button.get_accessible().set_name("Открыть diff")
        self.diff_button.set_tooltip_text("Изменения  ·  Ctrl+2")
        diff = box(4, row=True)
        put(diff, icon("changes", 16))
        self.added = put(diff, label("", "added"))
        self.removed = put(diff, label("", "removed"))
        self.diff_button.add(diff)
        put(bar, style(self.diff_button, "diff-link"))
        self.term_button = put(bar, tool("Терминал", self.toggle_drawer, "terminal",
                                         "Терминал  ·  Ctrl+`"))
        self.bot_button = put(bar, tool("AtriceBot", lambda: self.toggle_pane("bot"), "bot",
                                        "AtriceBot  ·  Ctrl+B"))
        self.bot_button.set_focus_on_click(False)
        self.panel_button = put(bar, tool("Сводка", lambda: self.hide_pane() if self.inspector.kind
                                         else self.open_pane("task"), "inspector", "Задача и сводка  ·  Ctrl+3"))

    def _conversation(self):
        self.messages = box(15, css="messages")
        self.transcript = put(self.center, scrolled(Column(self.messages), 64), True)
        self.follow = True
        scroll = self.transcript.get_vadjustment()
        scroll.connect("value-changed", self._track_position)
        scroll.connect("changed", self._keep_latest)
        self.blank_top = put(self.center, box(), True)
        self.form = box(8, css="form")
        self.wrap = put(self.center, Column(self.form))
        self.greeting = put(self.form, box(9, css="greeting"))
        put(self.greeting, brand(34))
        put(self.greeting, label("С чего начнём?", "welcome-title", center=True))
        self.summary_area = put(self.form, box(6, row=True, css="inline-actions"))
        self.compose = put(self.form, box(8, css="prompt"))
        entry = put(self.compose, Gtk.Overlay())
        self.editor = Gtk.TextView(wrap_mode=Gtk.WrapMode.WORD_CHAR, accepts_tab=False,
                                   left_margin=4, right_margin=4, top_margin=1, bottom_margin=1,
                                   pixels_above_lines=1, pixels_below_lines=1)
        self.editor.get_accessible().set_name("Текст запроса")
        self.buffer = self.editor.get_buffer()
        self.buffer.connect("changed", self._edited)
        pane = scrolled(self.editor, 45)
        pane.set_max_content_height(126)
        pane.set_propagate_natural_height(True)
        entry.add(pane)
        self.hint = label("", "placeholder")
        self.hint.set_valign(Gtk.Align.START)
        entry.add_overlay(self.hint)
        entry.set_overlay_pass_through(self.hint, True)
        tools = put(self.compose, box(4, row=True))
        self.save = put(tools, tool("Сохранить", self.save_note, "save",
                                    "Сохранить сообщением в чате  ·  Ctrl+S", size=17))
        self.profile = put(tools, menu_button("Учебный", self.profile_menu, "tasks", "Режим запроса"))
        self.count = put(tools, compact("", "note"), True)
        self.agent = put(tools, menu_button("Исполнитель", self.agent_menu, "down", "Исполнитель и модель"))
        self.agent.set_image_position(Gtk.PositionType.RIGHT)
        self.agent.get_image().set_margin_end(0)
        self.agent.get_image().set_margin_start(3)
        self.send = put(tools, tool("Отправить", self.submit, "send",
                                    "Отправить на стенд  ·  Ctrl+Enter", "submit", 18))
        self.queue = put(tools, action("В очередь", self.submit, "primary",
                                       "Поставить в учебную очередь  ·  Ctrl+Enter", "waiting"))
        self.stop = put(tools, tool("Запросить отмену", self.cancel, "stop", "Запросить отмену",
                                    "submit", 17))
        self.note_send = put(tools, tool("Сохранить сообщение", self.save_note, "save",
                                         "Сохранить сообщение  ·  Ctrl+S", "submit"))
        lower = put(self.form, box(3, row=True, css="below"))
        self.target = put(lower, menu_button("Дерево", self.target_menu, "branch", "Проект и рабочее дерево"))
        self.dirty = put(lower, icon("dot", 12, "old"))
        self.tree_status = put(lower, compact("", "note"), True)
        self.meter = put(lower, menu_button("Контекст", lambda: self.toggle_pane("context"),
                                            "context", "Расход, источники и время замера"))
        self.notice = put(self.form, status(""))
        self.blank_bottom = put(self.center, box(), True)

    def _track_position(self, scroll):
        self.follow = scroll.get_upper() - scroll.get_page_size() - scroll.get_value() < 2

    def _keep_latest(self, scroll):
        # Resize and terminal reveal must not move a reader away from older text.
        if self.follow:
            scroll.set_value(scroll.get_upper() - scroll.get_page_size())

    def _terminal_page(self):
        bar = put(self.console, box(7, row=True, css="terminal-head"))
        put(bar, icon("terminal", 16))
        self.pty_title = put(bar, label("Терминал", "strong"))
        self.pty_status = put(bar, compact("Клиент отключён", "muted"), True)
        self.attach_button = put(bar, action("Подключить", self.attach, "outline"))
        self.detach_button = put(bar, action("Отсоединить", self.detach, "outline"))
        put(bar, tool("Свернуть терминал", self.toggle_drawer, "close", "Свернуть без отсоединения"))
        self.detach_button.set_sensitive(False)
        if self.terminal:
            put(self.console, self.terminal.widget, True)
            style(self.terminal.widget, "console")
            self.pty_status.set_text("Эхо-клиент · ввод не исполняется")
        else:
            self.attach_button.set_sensitive(False)
            hint = ("Нужен системный пакет gir1.2-vte-2.91." if self.demo
                    else "Подключение к сессии агента пока недоступно.")
            put(self.console, label(hint, "muted", center=True), True)
        self.console.set_size_request(-1, 136)

    def _pty_status(self, text):
        available = self.terminal.supports(self.state.session)
        if not available:
            text = "Учебный PTY есть только у четырёх исходных чатов."
        self.pty_status.set_text(text)
        self.pty_status.set_tooltip_text(text)
        active = self.terminal.term is not None
        self.attach_button.set_sensitive(available and not active)
        self.detach_button.set_sensitive(active)
        painted(self.term_button, "active-pty", active)

    def attach(self):
        if self.terminal:
            self.run(lambda: self.terminal.attach(self.state.session), redraw=False)

    def detach(self):
        if self.terminal:
            self.terminal.detach()

    def toggle_drawer(self):
        self.set_drawer(not self.drawer_open)

    def set_drawer(self, show):
        if self.drawer_open and not show:
            self.drawer_size = self.console.get_allocated_height()
        self.drawer_open = show
        visible(self.console, show)
        painted(self.term_button, "chosen", show)
        if show:
            height = self.vertical.get_allocated_height()
            target = self.drawer_size or max(216, int(height * .36))
            self.vertical.set_position(max(260, height - target))
            if self.terminal and self.terminal.term:
                focus_mapped(self.terminal.term)
            elif self.attach_button.get_sensitive():
                focus_mapped(self.attach_button)
            else:
                self.focus()
        else:
            self.focus()

    def toggle_pane(self, name):
        if self.inspector.kind == name:
            self.hide_pane()
        else:
            self.open_pane(name)

    def _pane_buttons(self):
        key = self.inspector.kind
        painted(self.diff_button, "chosen", key == "changes")
        painted(self.bot_button, "chosen", key == "bot")
        painted(self.panel_button, "chosen", key in ("task", "context"))
        painted(self.meter, "chosen", key == "context")

    def open_pane(self, key):
        opening = not self.inspector.kind
        if key == "bot" and self.inspector.kind != "bot":
            self.selected_fragment = self._selection()
        elif key != "bot":
            self.selected_fragment = None
        self.inspector.kind = key
        self.inspector.draw()
        visible(self.inspector.widget, True)
        self._pane_buttons()
        self._fit()
        if opening:
            total = self.window.get_allocated_width() - (252 if self.nav.get_visible() else 0)
            target = self.inspector_size or max(420, int(total * .43))
            self.split.set_position(max(440, total - target))
        if key == "bot" and self.inspector.question and not self.selected_fragment:
            focus_mapped(self.inspector.question)
        elif key != "bot":
            focus_mapped(self.inspector.tabs[key])

    def hide_pane(self):
        if self.inspector.kind:
            width = self.inspector.widget.get_allocated_width()
            if width > 1:
                self.inspector_size = width
        self.inspector.kind = None
        self.selected_fragment = None
        visible(self.inspector.widget, False)
        self._pane_buttons()
        self._fit()
        self.focus()

    def show_page(self, index):
        if index == 0:
            self.hide_pane()
            self.set_drawer(False)
        elif index == 3:
            self.set_drawer(True)
        else:
            self.open_pane("changes" if index == 1 else "task")

    def render(self):
        scope = self.state.current.scope
        project = next(p for p in self.state.projects if p.key == scope.project)
        self.head_project.set_text(project.name)
        self.head_project.set_tooltip_text(project.name)
        self.heading.set_text(self.state.current.name)
        self.heading.set_tooltip_text(self.state.current.name)
        self.target.set_label(self.state.tree.alias if self.state.tree else "Локальный архив")
        if self.terminal and not self.terminal.term:
            self._pty_status("Эхо-клиент · ввод не исполняется")
        self.pty_title.set_text("Терминал" + ("  ·  " + self.state.tree.alias if self.state.tree else ""))
        self.agent.set_label(project.agent or "Без агента")
        self.profile.set_label("Заметка" if not self.demo or scope in self.notes_only else "Стенд")
        self.loading = True
        self.buffer.set_text(self.state.draft)
        self.loading = False
        self._state_changed()
        self.focus()

    def _state_changed(self):
        state = self.state
        self._nav_rows()
        phase = state.task.phase if state.task else None
        self.phase_label.set_text(PHASE.get(phase, ""))
        visible(self.phase_label, phase is not None)
        painted(self.phase_label, "old", phase in (Phase.REVIEW, Phase.CANCEL_REQUESTED))
        painted(self.phase_label, "removed", phase == Phase.STALE)
        painted(self.phase_label, "live", phase in (Phase.RUNNING, Phase.WAITING))
        painted(self.phase_label, "added", phase == Phase.APPROVED)
        visible(self.diff_button, state.tree is not None)
        self.dirty.set_tooltip_text(scope_status(state))
        self.tree_status.set_text(scope_status(state) if state.tree else "")
        self.tree_status.set_tooltip_text(scope_status(state))
        self.target.set_tooltip_text(scope_status(state) + (" · Проверены только файлы снимка"
                                                           if state.snapshot else ""))
        visible(self.dirty, bool(state.tree))
        painted(self.dirty, "removed", not state.snapshot)
        if state.snapshot:
            counts = [changes(file.patch) for file in state.snapshot.files]
            self.added.set_text(f"+{sum(a for a, _ in counts)}")
            self.removed.set_text(f"−{sum(b for _, b in counts)}")
        else:
            self.added.set_text("—")
            self.removed.set_text("")
        self._meters()
        self._messages()
        self._controls()
        self._edited()
        self.inspector.draw()
        self._default_notice()

    def _default_notice(self):
        state = self.state
        if self.demo and not state.snapshot:
            self.show_notice("Файлы недоступны. Отправка и одобрение закрыты.")
        elif state.task and state.task.phase == Phase.STALE:
            self.show_notice("Снимок изменён. Старое согласие недействительно.")
        else:
            self.show_notice("")

    def show_notice(self, text):
        self.notice.set_text(text)
        visible(self.notice, bool(text))

    def _messages(self, offset=0):
        clear(self.messages)
        self.texts = []
        messages = self.state.messages
        for item in (self.blank_top, self.blank_bottom, self.greeting):
            visible(item, not messages)
        visible(self.transcript, bool(messages))
        start = max(0, len(messages) - offset - 25)
        if start:
            put(self.messages, action("Раньше", lambda: self._messages(offset + 25), "quiet"))
        for turn in timeline(messages[start:len(messages) - offset]):
            own = turn.author == "Вы"
            if not own:
                head = put(self.messages, box(7, row=True, css="speaker"))
                put(head, icon("code" if turn.author != "Стенд" else "tasks", 17, "brand-ink"))
                put(head, label(turn.author, "strong"))
                put(head, label(turn.visible[0].at, "note"))
                if turn.events:
                    self._events(head, turn.events)
            for msg in turn.visible:
                if own:
                    text = selectable(msg.text, "bubble")
                    text.set_max_width_chars(58)
                    put(self.messages, Column(text, 570, right=True))
                else:
                    text = put(self.messages, selectable(msg.text, "message"))
                text.set_tooltip_text(msg.author + "  ·  " + msg.at)
                self.texts.append(text)
        if offset:
            put(self.messages, action("Позже", lambda: self._messages(offset - 25), "quiet"))
        elif self.state.task and self.state.task.phase in (Phase.REVIEW, Phase.APPROVED):
            self._activity()
        self.messages.show_all()
        adj = self.transcript.get_vadjustment()
        self.follow = not offset
        adj.set_value(0 if offset else adj.get_upper())

    def _events(self, head, events):
        reveal = put(self.messages, Gtk.Revealer(transition_type=Gtk.RevealerTransitionType.NONE))
        rows = box(6)
        for event in events:
            row = put(rows, box(8, row=True))
            put(row, label(event.at, "note"))
            self.texts.append(put(row, selectable(event.text, "muted"), True))
        reveal.add(rows)

        def toggle():
            expanded = not reveal.get_reveal_child()
            reveal.set_reveal_child(expanded)
            details.set_image(icon("down" if expanded else "right", 14))

        details = put(head, action(f"Ход задачи · {len(events)}", toggle, "quiet", symbol="right", size=14))

    def _activity(self):
        files = self.state.snapshot.files
        activity = put(self.messages, box(6, css="activity"))
        line = put(activity, box(5, row=True))
        reveal = Gtk.Revealer(transition_type=Gtk.RevealerTransitionType.NONE)

        def toggle():
            expanded = not reveal.get_reveal_child()
            reveal.set_reveal_child(expanded)
            details.set_image(icon("down" if expanded else "right", 14))

        details = put(line, action(f"Файлы задачи · {len(files)}", toggle, "quiet",
                                   "Показать файлы", "right", size=14))
        put(line, Gtk.Label(), True)
        review = put(line, action("Проверить изменения", lambda: self.open_pane("changes"),
                                  "link", symbol="changes", size=15))
        review.set_tooltip_text("Открыть diff  ·  Ctrl+2")
        rows = box(4)
        for index, file in enumerate(files):
            row = put(rows, box(6, row=True))
            put(row, action(file.name, lambda i=index: self.open_file(i), "quiet", symbol="file", size=14))
            put(row, Gtk.Label(), True)
            added, removed = changes(file.patch)
            put(row, label(f"+{added}", "added"))
            put(row, label(f"−{removed}", "removed"))
        reveal.add(rows)
        put(activity, reveal)

    def open_file(self, index):
        self.inspector.file_index = index
        self.inspector.show_file = False
        self.open_pane("changes")

    def _controls(self):
        area = self.summary_area
        clear(area)
        state = self.state
        if state.blocked_by:
            other = next(c for p in state.projects if p.key == state.current.scope.project
                         for c in p.chats if c.name == state.blocked_by)
            target = put(area, action("Дерево занято", lambda: self.select(other.scope),
                                      "quiet", "Открыть занятую задачу", "waiting", size=14))
            target.set_tooltip_text(f"Перейти в чат «{other.name}»")
            put(area, compact(other.name, "note"), True)
        if state.task:
            self.task_actions(area, inline=True)
        for child in area.get_children():
            child.show_all()
        visible(area, bool(area.get_children()))

    def task_actions(self, area, *, inline=False):
        task = self.state.task
        key, phase = task.review, task.phase
        if phase in (Phase.RUNNING, Phase.CANCEL_REQUESTED):
            if inline:
                put(area, compact("Ждём ответ учебного стенда", "muted"), True)
            put(area, action("Ответ стенда", lambda: self.run(lambda: self.tasks.collect(key)), "outline"))
            if phase == Phase.RUNNING and not inline:
                put(area, action("Запросить отмену", self.cancel, "danger"))
        elif phase == Phase.WAITING:
            if not self.state.blocked_by:
                put(area, action("Запустить на стенде", lambda: self.run(lambda: self.tasks.start(key)), "primary"))
            put(area, action("Снять с очереди", lambda: self.run(lambda: self.tasks.withdraw(key)), "danger"))
        elif phase == Phase.APPROVED:
            put(area, action("Сводка передачи…", self.handoff, "outline", modal=True))
            put(area, action("Отозвать согласие", lambda: self.run(lambda: self.tasks.revoke(key)), "danger"))

    def _meters(self):
        summary = overview(self.state, int(time.time()))
        self.meter.set_label(summary)
        self.meter.get_accessible().set_name(summary)

    def _refresh_status(self):
        try:
            fresh = self.source.read()
        except (Invalid, OSError):
            self.show_notice("Снимок недоступен. Проверьте локальный архив.")
            return True
        if (fresh.snapshot, fresh.task, fresh.blocked_by) != (
                self.state.snapshot, self.state.task, self.state.blocked_by):
            self.state = fresh
            self.selected_fragment = None
            self._state_changed()
        else:
            self.state = replace(self.state, metrics=fresh.metrics)
            self._meters()
            if self.inspector.kind == "context":
                self.inspector.usage()
        return True

    def _popup(self, anchor, heading, detail, entries=()):
        if self.popover:
            self.popover.destroy()
        pop = self.popover = Gtk.Popover.new(anchor)
        style(pop, "desk")
        body = box(8, pad=10)
        body.set_size_request(275, -1)
        put(body, label(heading, "strong", wrap=True))
        put(body, label(detail, "muted", wrap=True))

        def choose(fn):
            pop.popdown()
            GLib.idle_add(lambda: (fn(), False)[1])

        for name, callback in entries:
            put(body, action(name, lambda fn=callback: choose(fn), "outline"))
        pop.add(body)
        pop.show_all()
        pop.popup()

    def target_menu(self):
        state = self.state
        project = next(p for p in state.projects if p.key == state.current.scope.project)
        if state.tree:
            detail = f"{scope_status(state)} · {state.tree.alias}\nУчебная база Git  {state.tree.base[:12]}"
            items = [("О рабочем дереве…", self.tree_info)]
        else:
            detail = "Локальный проект A26. Данные не передаются."
            items = []
        for p in state.projects:
            if p.key != project.key:
                items.append(("Перейти в «" + p.name + "»", lambda target=p.selected: self.select(target)))
        self._popup(self.target, project.name, detail, items)

    def profile_menu(self):
        scope = self.state.current.scope

        def change():
            if self.state.current.scope != scope:
                return
            if scope in self.notes_only:
                self.notes_only.remove(scope)
            else:
                self.notes_only.add(scope)
            self.profile.set_label("Заметка" if scope in self.notes_only else "Стенд")
            self._edited()
            self.focus()
        if not self.demo:
            self._popup(self.profile, "Только локальные записи",
                        "В A26 сообщения остаются в архиве этого компьютера.")
            return
        notes = scope in self.notes_only
        self._popup(self.profile, "Режим сообщения",
                    "Заметка остаётся в истории. Стенд принимает учебные задачи без модели, сети и ВМ. "
                    "Выбор действует в этом чате до закрытия окна.",
                    [("Использовать стенд" if notes else "Писать заметки", change)])

    def agent_menu(self):
        tree = self.state.tree
        self._popup(self.agent, tree.executor if tree else "Агент не подключён",
                    "Учебный исполнитель закреплён за деревом. Модель не подключена. "
                    "Ответы заданы заранее." if tree else
                    "Выбор модели станет доступен после подключения канала агента.")

    def tree_info(self):
        tree = self.state.tree
        if tree:
            dialog(self.window, "Рабочее дерево", "Понятно",
                   "Сравниваются только два файла снимка. Владелец сохраняет отдельные правки в owner. "
                   "Worktree не изолирует секреты. Нет автоочистки, переноса в Git или выдачи гостю.",
                   f"{tree.alias}  ·  {tree.executor}\nСоздано в detached HEAD. Текущий HEAD не проверяется.\n"
                   f"База Git  {tree.base}\n{scope_status(self.state)}\n\n{tree.location}\n\n"
                   "Незарегистрированные файлы остаются на диске после закрытия.")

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

    def _selection(self):
        if self.drawer_open and self.terminal:
            selected = self.terminal.selection()
            if selected:
                return selected
        for item in self.texts:
            if not item.get_mapped():
                continue
            selected, start, end = item.get_selection_bounds()
            if selected:
                return item.get_text()[start:end]
        buffers = [self.buffer]
        if self.inspector.kind == "changes" and self.inspector.code:
            buffers.insert(0, self.inspector.code.get_buffer())
        for source in buffers:
            bounds = source.get_selection_bounds()
            if bounds:
                return source.get_text(*bounds, True)
        return ""

    def preview(self):
        def show():
            selected = self._selection() or self.selected_fragment or ""
            self.selected_fragment = None
            fragment = Fragment(self.state.session, selected)
            self.bot.preview(fragment)
            try:
                if dialog(self.window, "Передать один фрагмент?", "Разрешить один раз",
                          f"Получатель — учебная панель AtriceBot. Чат «{self.state.current.name}». "
                          "Передаётся только показанный текст.", fragment.text):
                    self.bot.allow_once(fragment)
            finally:
                self.bot.discard_preview()
            self.inspector.bot()
        self.run(show, redraw=False)

    def ask_bot(self, session, entry):
        def ask():
            self.bot.ask(session, entry.get_text())
            self.bot_drafts.pop(session, None)
            self.inspector.bot()
            if self.inspector.question:
                focus_mapped(self.inspector.question)
        self.run(ask, redraw=False)

    def revoke_bot(self):
        def forget():
            self.bot.revoke()
            self.bot_drafts.pop(self.state.session, None)
            self.selected_fragment = None
            self.inspector.bot()
        self.run(forget, redraw=False)

    def text(self):
        return self.buffer.get_text(*self.buffer.get_bounds(), True)

    def _edited(self, *_):
        if self.loading:
            return
        state = self.state
        notes = state.current.scope in self.notes_only
        text = self.text()
        size = len(text.encode())
        self.hint.set_text(prompt_hint(state, notes))
        self.hint.set_ellipsize(Pango.EllipsizeMode.END)
        visible(self.hint, not text)
        help_text = ""
        if text and not notes and not (can_submit(state) or can_queue(state)):
            help_text = "Ctrl+S  ·  В заметки"
        self.count.set_text(f"{size} Б / 16 КиБ" if size > 12000 else help_text)
        valid = bool(text.strip()) and size <= MAX_TEXT
        running = state.task and state.task.phase == Phase.RUNNING
        queue = can_queue(state) and not notes
        visible(self.queue, bool(queue))
        visible(self.stop, bool(running and not notes))
        visible(self.send, not notes and not queue and not running)
        visible(self.note_send, notes)
        visible(self.save, not notes)
        if running:
            self.stop.set_sensitive(True)
        self.note_send.set_sensitive(valid)
        self.save.set_sensitive(valid)
        self.queue.set_sensitive(valid and bool(self.tasks) and queue)
        self.send.set_sensitive(valid and bool(self.tasks) and can_submit(state) and not notes)
        self.send.set_tooltip_text("Отправить на стенд  ·  Ctrl+Enter" if can_submit(state) else
                                   ("Сначала завершите проверку задачи" if self.demo else "Агент не подключён"))
        self.cancel_timer()
        if text != state.draft:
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
            self.show_notice(str(exc) if isinstance(exc, Invalid) else
                                 "Ошибка локального хранилища. Проверьте права и свободное место.")
            return False

    def refresh(self):
        if self.persist():
            self.run(lambda: None)

    def save_note(self):
        if self.save.get_sensitive():
            self.run(lambda: self.source.save(self.state.current.scope, self.text()), preserve=False)

    def submit(self):
        if self.note_send.get_visible() or not self.tasks:
            self.save_note()
        elif self.queue.get_sensitive():
            self.run(lambda: self.tasks.enqueue(self.state.session, self.text()), preserve=False)
        elif self.send.get_sensitive():
            self.run(lambda: self.tasks.submit(self.state.session, self.text()), preserve=False)

    def cancel(self):
        if self.tasks and self.state.task and self.state.task.phase == Phase.RUNNING:
            key = self.state.task.review
            self.run(lambda: self.tasks.cancel(key))

    def select(self, scope):
        if scope == self.state.current.scope:
            self.search.set_text("")
            self.focus()
            return True

        def change():
            self.source.select(scope, self.text())
            self._changed_scope()
        return self.run(change, preserve=False)

    def _changed_scope(self):
        self.detach()
        self.set_drawer(False)
        self.hide_pane()
        self.inspector.reset()
        self.search.set_text("")
        self.folded.discard(self.source.read().current.scope.project)

    def new_task(self):
        def insert():
            self.source.new_chat(new_title(self.state), self.text())
            self._changed_scope()
        self.run(insert, preserve=False)

    def named_chat(self, project):
        if project.key == self.state.current.scope.project or self.select(project.selected):
            self.create("Новый чат", self.source.new_chat)

    def rename_chat(self):
        chat = self.state.current
        self.create("Переименовать чат", lambda name, text: self.source.rename(chat.scope, name, text),
                    chat.name)

    def create(self, name, fn, initial=""):
        dlg = Gtk.Dialog(title=name, transient_for=self.window, modal=True, destroy_with_parent=True)
        style(dlg, "desk")
        dlg.add_button("Отмена", Gtk.ResponseType.CANCEL)
        style(dlg.add_button("Сохранить" if initial else "Создать", Gtk.ResponseType.OK), "primary")
        field = edit("Название", name, 60)
        field.set_margin_top(16)
        field.set_margin_bottom(16)
        field.set_margin_start(16)
        field.set_margin_end(16)
        field.set_text(initial)
        field.set_activates_default(True)
        dlg.set_default_size(360, -1)
        dlg.set_default_response(Gtk.ResponseType.OK)
        dlg.get_content_area().add(field)
        dlg.show_all()
        field.grab_focus()
        value = field.get_text().strip() if dlg.run() == Gtk.ResponseType.OK else None
        dlg.destroy()
        if value is not None and value != initial:
            def create():
                fn(value, self.text())
                if not initial:
                    self._changed_scope()
            self.run(create, preserve=False)

    def focus(self):
        self.editor.grab_focus()

    def toggle_theme(self):
        self.dark = theme(not self.dark)
        self.theme_button.set_image(icon("sun" if self.dark else "moon", 17))
        if self.inspector.kind == "changes":
            self.inspector.changes()

    def help(self):
        dialog(self.window, "Клавиши рабочей области", "Закрыть",
               "Ctrl+N   Новая задача       F2   Переименовать чат\n"
               "Ctrl+K   Найти чат                Ctrl+L   Перейти в редактор\n"
               "Ctrl+Tab / Ctrl+Shift+Tab   Следующий / предыдущий чат\n"
               "Ctrl+S   Сохранить сообщение локально\n"
               "Ctrl+Enter   Отправить на стенд, поставить в очередь или записать заметку\n"
               "Enter   Новая строка\n\n"
               "Ctrl+1   Только чат             Ctrl+2   Изменения\n"
               "Ctrl+3   Задача                    Ctrl+4 или Ctrl+`   Терминал\n"
               "Ctrl+B   AtriceBot                Esc   Закрыть открытую панель\n"
               "Ctrl+Shift+L   Боковое меню     Ctrl+Shift+D   Тема\n"
               "F5   Обновить снимок         Ctrl+Q   Закрыть окно\n\n"
               "Терминал получает клавиши, кроме Ctrl+`. Свернуть можно без отсоединения.")

    def hotkeys(self, key):
        mods = key.state & Gtk.accelerator_get_default_mod_mask()
        ctrl = Gdk.ModifierType.CONTROL_MASK
        shifted = ctrl | Gdk.ModifierType.SHIFT_MASK
        if mods == ctrl and key.keyval in (Gdk.KEY_grave, Gdk.KEY_Cyrillic_io):
            self.toggle_drawer()
            return True
        if self.terminal and self.terminal.term and self.terminal.term.is_focus():
            return False
        if key.keyval == Gdk.KEY_Escape:
            if self.search.is_focus():
                self.search.set_text("")
                self.focus()
            elif self.inspector.kind:
                self.hide_pane()
            elif self.drawer_open:
                self.set_drawer(False)
            else:
                return False
            return True
        function_keys = {Gdk.KEY_F1: self.help, Gdk.KEY_F2: self.rename_chat, Gdk.KEY_F5: self.refresh}
        if not mods and key.keyval in function_keys:
            function_keys[key.keyval]()
            return True
        if mods not in (ctrl, shifted):
            return False
        if key.keyval in (Gdk.KEY_Tab, Gdk.KEY_ISO_Left_Tab):
            scopes = [row.scope for p in self.state.projects for row in p.chats]
            idx = scopes.index(self.state.current.scope)
            self.select(scopes[(idx + (-1 if mods == shifted else 1)) % len(scopes)])
            return True
        name = Gdk.keyval_name(key.keyval)
        if name not in ("Return", "KP_Enter"):
            name = chr(Gdk.keyval_to_unicode(key.keyval)).lower().translate(str.maketrans("илтйыдв", "bknqsld"))
        if mods == shifted:
            keys = {"d": self.toggle_theme, "l": self.toggle_nav}
        else:
            keys = {"b": lambda: self.toggle_pane("bot"), "l": self.focus,
                    "k": self.find_chat, "n": self.new_task, "q": self.window.close,
                    "s": self.save_note, "Return": self.submit, "KP_Enter": self.submit,
                    "1": lambda: self.show_page(0), "2": lambda: self.toggle_pane("changes"),
                    "3": lambda: self.toggle_pane("task"), "4": self.toggle_drawer}
        if name in ("Return", "KP_Enter", "s") and not self.editor.is_focus():
            return False
        if name in keys:
            keys[name]()
            return True
        return False

    def find_chat(self):
        if not self.nav.get_visible():
            self.toggle_nav()
        focus_mapped(self.search)
        self.search.select_region(0, -1)

    def close(self):
        if not self.persist():
            return False
        self.detach()
        if self.tick:
            GLib.source_remove(self.tick)
            self.tick = None
        self.window.disconnect(self.allocation)
        return True
