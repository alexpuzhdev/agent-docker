"""Secondary views. Only one inspector page is visible beside the conversation."""

import time

from desk_model import Phase
from desk_view import PHASE, age, changes, gauge, review_text, scope_status
from desk_widgets import (action, clear, compact, icon, line, painted, selectable, tint, tool)
from notebook import Invalid
from widgets import Gdk, GLib, Gtk, box, edit, label, put, scrolled, style

TABS = {"changes": "Изменения", "task": "Задача", "context": "Контекст", "bot": "Bot"}


class Inspector:
    def __init__(self, desk):
        self.desk = desk
        self.kind = None
        self.code = None
        self.file_index = 0
        self.show_file = False
        self.expanded = True
        self.widget = box(css="inspector")
        self.widget.set_size_request(390, -1)
        bar = put(self.widget, box(2, row=True, css="tabbar"))
        self.tabs = {}
        for key, name in TABS.items():
            tab = put(bar, action(name, lambda k=key: desk.open_pane(k), "tab"))
            tab.set_focus_on_click(False)
            self.tabs[key] = tab
        put(bar, Gtk.Label(), True)
        put(bar, tool("Закрыть панель", desk.hide_pane, "close", "Закрыть панель  ·  Esc"))
        self.stack = put(self.widget, Gtk.Stack(homogeneous=False), True)
        self.diff = box(css="diff-pane")
        self.stack.add_named(self.diff, "changes")
        self.result = box(14, pad=18)
        self.context = box(14, pad=18)
        self.bot_area = box(11, pad=18)
        for key, body in (("task", self.result), ("context", self.context)):
            self.stack.add_named(scrolled(body, 90), key)
        self.stack.add_named(self.bot_area, "bot")

    def reset(self):
        self.file_index = 0
        self.show_file = False
        self.expanded = True
        self.code = None
        for area in (self.diff, self.result, self.context, self.bot_area):
            clear(area)

    def draw(self):
        if not self.kind:
            return
        for key, tab in self.tabs.items():
            painted(tab, "current", key == self.kind)
        self.stack.set_visible_child_name(self.kind)
        {"changes": self.changes, "task": self.task, "context": self.usage,
         "bot": self.bot}[self.kind]()

    def choose_file(self, index):
        self.file_index = index
        self.changes()

    def toggle_file(self):
        self.show_file = not self.show_file
        self.changes()

    def changes(self):
        clear(self.diff)
        self.code = None
        desk = self.desk
        state, page = desk.state, self.diff
        if not state.snapshot:
            body = box(8, pad=18)
            put(page, scrolled(body, 90), True)
            put(body, label("Нет доступного снимка", "subhead"))
            put(body, label(scope_status(state) + ". Без проверяемых данных одобрение и передача закрыты.",
                            "muted", wrap=True))
            page.show_all()
            return
        files = state.snapshot.files
        if self.file_index >= len(files):
            self.file_index = 0
        file = files[self.file_index]
        scope = put(page, box(6, row=True, css="pane-scope"))
        put(scope, icon("branch"))
        put(scope, compact(f"{state.tree.alias}  ←  {state.tree.base[:10]}", "mono"), True)
        put(scope, label("Есть изменения" if any(f.patch or f.untracked for f in files)
                         else "Без изменений", "note"))
        put(scope, tool("О дереве задачи", desk.tree_info, "folder", modal=True))
        put(scope, tool("Обновить снимок", desk.refresh, "refresh", "Обновить снимок  ·  F5"))
        files_area = put(page, box(2, css="file-tree"))

        def toggle_tree():
            self.expanded = not self.expanded
            self.changes()

        header = put(files_area, box(5, row=True))
        put(header, action(f"Файлы снимка · {len(files)}", toggle_tree, "quiet",
                           symbol="down" if self.expanded else "right", size=13))
        put(header, Gtk.Label(), True)
        put(header, action("Открыть файл" if not self.show_file else "Показать diff",
                           self.toggle_file, "small-action"))
        if self.expanded:
            for i, item in enumerate(files):
                key = item.name + ("  ·  новый" if item.untracked else "")
                btn = Gtk.Button()
                btn.get_accessible().set_name(key)
                btn.connect("clicked", lambda _, index=i: self.choose_file(index))
                row = box(8, row=True)
                put(row, icon("file", 15))
                put(row, compact(item.name, "filename"), True)
                if item.untracked:
                    put(row, label("новый", "added"))
                added, removed = changes(item.patch)
                put(row, label(f"+{added}", "added"))
                put(row, label(f"−{removed}", "removed"))
                btn.add(row)
                put(files_area, style(btn, "file-row"))
                painted(btn, "chosen", self.file_index == i)
        else:
            put(files_area, compact(file.name, "filename"))
        frame = put(page, box(css="source"), True)
        view = self.code = Gtk.TextView(editable=False, monospace=True, wrap_mode=Gtk.WrapMode.NONE,
                                        top_margin=12, bottom_margin=12, left_margin=13, right_margin=12,
                                        pixels_above_lines=2, pixels_below_lines=2)
        view.get_accessible().set_name("Файл" if self.show_file else "Построчный diff")
        buffer = view.get_buffer()
        if self.show_file:
            buffer.set_text(file.content)
        else:
            for key, fg, bg in (("+", "plus", "added"), ("-", "minus", "removed"), ("@", "brand", "accent")):
                buffer.create_tag(key, foreground=tint(fg), paragraph_background=tint(bg))
            for i, text in enumerate(file.patch.splitlines(True)):
                if i >= 2 and text[0] in "+-@":
                    buffer.insert_with_tags_by_name(buffer.get_end_iter(), text, text[0])
                else:
                    buffer.insert(buffer.get_end_iter(), text)
            if not file.patch:
                buffer.set_text("Файл совпадает с базой.")
        viewport = put(frame, scrolled(view, 85), True)
        viewport.set_policy(Gtk.PolicyType.AUTOMATIC, Gtk.PolicyType.AUTOMATIC)
        footer = put(page, box(8, css="review-footer"))
        bar = put(footer, box(6, row=True))
        digest = state.snapshot.digest
        put(bar, compact(f"SHA-256  {digest[:14]}…", "mono"), True).set_tooltip_text(digest)
        put(bar, tool("Копировать SHA-256", lambda: Gtk.Clipboard.get(Gdk.SELECTION_CLIPBOARD).set_text(
            digest, -1), "copy", size=15))
        put(bar, action("Результат", lambda: desk.open_pane("task"), "small-action"))
        if state.task and state.task.phase == Phase.REVIEW:
            bar = put(footer, box(7, row=True))
            put(bar, label("Только два файла", "muted"), True)
            put(bar, action("Отклонить", lambda: desk.review(False), "danger"))
            put(bar, action("Одобрить SHA…", lambda: desk.review(True), "primary", modal=True))
        elif state.task and state.task.phase == Phase.APPROVED:
            desk.task_actions(footer)
        else:
            message = PHASE[state.task.phase] if state.task else "Нет результата в этом чате"
            put(footer, compact(message + " · Просмотр дерева", "muted"))
        page.show_all()

    def task(self):
        desk = self.desk
        state, body = desk.state, self.result
        clear(body)
        if not state.tree:
            put(body, label("Агент не подключён", "subhead"))
            put(body, label("Доступны проекты и черновики A26. Управление сессиями требует "
                            "подключения канала агента.", "muted", wrap=True))
            body.show_all()
            return
        task = state.task
        put(body, label(state.current.name, "subhead", wrap=True))
        line(body, "Исполнитель", state.tree.executor, "strong")
        line(body, "Состояние", PHASE[task.phase] if task else "Нет задачи", "strong")
        line(body, "Дерево", state.tree.alias, "mono")
        line(body, "Основа Git", state.tree.base[:12], "mono").set_tooltip_text(state.tree.base)
        line(body, "Файлы", scope_status(state))
        put(body, action("Сверить файлы и diff", lambda: desk.open_pane("changes"),
                         "outline", symbol="changes")).set_sensitive(bool(state.snapshot))
        if task:
            desk.task_actions(body)
            put(body, Gtk.Separator())
            if task.plan:
                put(body, label("План учебной задачи", "subhead"))
                steps = put(body, box(6))
                for i, step in enumerate(task.plan, 1):
                    put(steps, label(f"{i}.  {step}", "body", wrap=True))
            put(body, label("Проверки", "subhead"))
            if task.checks:
                put(body, label("Образец отчёта для учебного снимка. Код из дерева не исполнялся.",
                                "muted", wrap=True))
                for check in task.checks:
                    row = put(body, box(8, row=True))
                    put(row, icon("check", 15, "added"))
                    put(row, compact(check, "mono"), True)
                    put(row, label("Пример", "muted"))
            else:
                put(body, label("Для этого состояния проверенного отчёта нет.", "muted", wrap=True))
            put(body, label("Учебная квитанция", "subhead"))
            put(body, selectable(review_text(task.review), "identity"))
        if not task or not task.plan:
            put(body, label("План агента пока недоступен.", "muted", wrap=True))
        body.show_all()

    def usage(self):
        body, state = self.context, self.desk.state
        clear(body)
        put(body, label("Контекст и лимиты", "subhead"))
        put(body, label("Учебные показатели. Внешние сервисы не подключены." if state.session else
                        "Агент не подключён. Данных об использовании пока нет.", "muted", wrap=True))
        now = int(time.time())
        for row in state.metrics:
            val = gauge(row, now)
            group = put(body, box(6))
            unit = " токенов" if row.label in ("Контекст", "Расход") and row.value is not None and not val.stale else ""
            line(group, row.label, val.value + unit, "old" if val.stale else "strong")
            if val.fraction is not None:
                put(group, Gtk.ProgressBar(fraction=val.fraction))
            put(group, label(val.detail + " · " + age(row, now), "note", wrap=True))
        if state.tree:
            put(body, Gtk.Separator())
            put(body, label("Текущая сессия", "subhead"))
            put(body, selectable(state.session.session_id + f"  ·  g{state.session.generation}", "mono"))
            put(body, label("Файлы и история других чатов автоматически не передаются.",
                            "muted", wrap=True))
        body.show_all()

    def bot(self):
        desk, area = self.desk, self.bot_area
        clear(area)
        self.question = None
        header = put(area, box(8, row=True))
        put(header, icon("bot", 19, "brand-ink"))
        put(header, label("AtriceBot", "subhead"))
        if desk.bot is None:
            put(area, label("Чат недоступен до B54", "strong", wrap=True))
            put(area, scrolled(label("Отдельное приложение и передача названия проекта доступны "
                                     "в окне черновиков.", "muted", wrap=True), 80), True)
            area.show_all()
            return

        session = desk.state.session
        try:
            history = desk.bot.history(session)
        except (OSError, Invalid):
            put(area, label("Панель недоступна.", "old"))
            area.show_all()
            return
        put(header, compact("Учебная панель · без модели", "note"), True)
        put(area, compact(desk.state.current.name, "strong"))
        put(area, Gtk.Separator())
        messages = box(12)
        pane = put(area, scrolled(messages, 72), True)
        if not history:
            empty = put(messages, box(10))
            empty.set_margin_top(22)
            put(empty, icon("bot", 27, "brand-ink"))
            put(empty, label("Отдельный диалог", "strong", center=True))
            put(empty, label("Спросите о задаче или выделите фрагмент в чате, файле или терминале. "
                             "Перед передачей вы увидите точный текст.",
                             "muted", wrap=True, center=True))
        for item in history:
            bubble = selectable(item.text, "quote")
            bubble.set_max_width_chars(42)
            bubble.set_halign(Gtk.Align.END)
            put(messages, bubble)
            speaker = put(messages, box(6, row=True))
            put(speaker, icon("bot", 15, "brand-ink"))
            put(speaker, label("AtriceBot", "strong"))
            if item.from_selection:
                put(speaker, label("Получен один фрагмент", "note"))
            put(messages, label(item.reply, "body", wrap=True))
        put(area, compact("История хранится до отзыва или закрытия окна.", "note"))
        controls = put(area, box(6, row=True))
        preview = put(controls, action("Предпросмотр…", desk.preview, "outline",
                                       "Проверить и передать один выделенный фрагмент", "file",
                                       size=14, modal=True))
        preview.set_focus_on_click(False)
        put(controls, Gtk.Label(), True)
        put(controls, action("Отозвать доступ", desk.revoke_bot, "danger")).set_sensitive(bool(history))
        form = put(area, box(7, row=True))
        question = self.question = put(form, edit("Вопрос AtriceBot", "Спросить AtriceBot…", 512), True)
        question.set_text(desk.bot_drafts.get(session, ""))
        send = put(form, tool("Задать вопрос", lambda: desk.ask_bot(session, question),
                              "send", "Задать вопрос  ·  Enter", "submit", 18))
        question.connect("activate", lambda *_: send.clicked() if send.get_sensitive() else None)

        def changed(entry):
            desk.bot_drafts[session] = entry.get_text()
            send.set_sensitive(bool(entry.get_text().strip()))
        question.connect("changed", changed)
        changed(question)
        area.show_all()
        adj = pane.get_vadjustment()
        GLib.idle_add(lambda: adj.set_value(adj.get_upper()))
