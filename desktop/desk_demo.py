"""Synthetic adapters only. This is a private UI exercise, not a work/2 endpoint."""

from copy import deepcopy
from dataclasses import asdict
from datetime import datetime
import os
from pathlib import Path
import re
import secrets
import time

from desk_git import EXAMPLES, seed, snapshot
from desk_model import (BotTurn, Chat, Desk, Fragment, Message, Phase, Project, Reading, Review,
                        Scope, Session, Task, Tree, can_queue, can_submit)
from notebook import Invalid, PrivateArchive, check_text, title

PROJECTS = {item.project: item for item in EXAMPLES}
PLANS = {
    "mayak": ("Сверить расчёт суммы заказа.", "Ограничить итог нулём.",
              "Сравнить обычную и слишком большую скидки."),
    "orbita": ("Сравнить регистр букв.", "Убрать повторные пробелы.",
               "Проверить обычный и пустой запросы."),
}
BUSY = {Phase.RUNNING, Phase.CANCEL_REQUESTED, Phase.REVIEW}
CHANGED = "Изменились задача, сессия или SHA. Проверьте снимок заново."


def _session(scope):
    return Session(scope, f"demo-{scope.project}-{scope.chat}", 1)


def _review(scope, base, digest, task_id):
    example = PROJECTS[scope.project]
    return Review(_session(scope), task_id, example.alias, base, example.executor, digest)


def _task(scope, base, digest, phase):
    key = _review(scope, base, digest, secrets.token_hex(8))
    return {"review": asdict(key), "phase": phase.name}


def _chat(key, name):
    return {"id": key, "name": title(name), "draft": "", "messages": [], "task": None}


def _say(chat, author, text):
    check_text(text)
    if not text.strip():
        raise Invalid("Введите сообщение.")
    chat["messages"].append(asdict(Message(author, text, datetime.now().strftime("%H:%M"))))


def _initial():
    invoice = _chat("invoice", "Скидка больше суммы")
    _say(invoice, "Вы", "При скидке больше стоимости заказа итог уходит в минус. "
         "Исправь расчёт и проверь оба граничных случая.")
    _say(invoice, "Codex", "В invoice.py скидка вычиталась без проверки нижней границы. "
         "Теперь к оплате остаётся минимум 0 копеек.")
    _say(invoice, "Codex", "Добавил два примера в test_invoice.py. При сумме 400 и скидке 500 "
         "итог равен 0. При скидке 100 покупатель заплатит 300.")
    tax = _chat("tax", "Округление налога")
    _say(tax, "Вы", "Собрать примеры с дробной ставкой налога для следующей проверки.")
    spaces = _chat("spaces", "Пробелы в поиске")
    _say(spaces, "Вы", "Нормализуй регистр и повторные пробелы в поисковой строке.")
    _say(spaces, "Стенд", "Учебная задача в работе. Запросите результат или отмену.")
    sort = _chat("sort", "Порядок выдачи")
    _say(sort, "Вы", "Для одинакового рейтинга нужен стабильный порядок результатов.")
    return {"mayak": [invoice, tax], "orbita": [spaces, sort]}


def _validate(data):
    def require(ok):
        if not ok:
            raise Invalid("Повреждён учебный архив. Исходные файлы оставлены на месте.")

    require(set(data) == {"schema", "active", "projects", "sampled"}
            and type(data["schema"]) is int and data["schema"] == 1
            and type(data["sampled"]) is int and 0 < data["sampled"] < 2**40
            and set(data["projects"]) == PROJECTS.keys() and data["active"] in PROJECTS)
    tasks = set()
    for pid, row in data["projects"].items():
        require(set(row) == {"base", "selected", "chats"} and type(row["chats"]) is list
                and re.fullmatch("[0-9a-f]{40}", row["base"]))
        ids, names = set(), set()
        writers = 0
        for chat in row["chats"]:
            key, name = chat["id"], title(chat["name"]).casefold()
            require(set(chat) == {"id", "name", "draft", "messages", "task"}
                    and re.fullmatch("[a-z0-9]{1,24}", key) and key not in ids and name not in names)
            ids.add(key)
            names.add(name)
            check_text(chat["draft"])
            require(type(chat["messages"]) is list)
            for msg in chat["messages"]:
                require(set(msg) == {"author", "text", "at"}
                        and msg["author"] in ("Вы", "Стенд", "Codex", "Claude")
                        and re.fullmatch(r"[0-9]{2}:[0-9]{2}", msg["at"]))
                check_text(msg["text"])
            task = chat["task"]
            if task is None:
                continue
            require(set(task) == {"review", "phase"} and task["phase"] in Phase.__members__)
            review = task["review"]
            task_id, digest = review["task_id"], review["digest"]
            require(re.fullmatch("[0-9a-f]{16}", task_id) and task_id not in tasks
                    and re.fullmatch("[0-9a-f]{64}", digest)
                    and type(review["session"]["generation"]) is int
                    and review == asdict(_review(Scope(pid, key), row["base"], digest, task_id)))
            tasks.add(task_id)
            writers += Phase[task["phase"]] in BUSY
        require(row["selected"] in ids and writers <= 1)


class Demo(PrivateArchive):
    def __init__(self, path=None):
        data = Path(os.getenv("XDG_DATA_HOME") or Path.home() / ".local/share")
        self.path = path if path is not None else data / "atrice-desktop-preview"
        self.bot = DemoBot(self)
        self.queue_samples = {}
        super().__init__(self.path, "demo.json", _validate, lambda: None)
        if self.book is None:
            try:
                self._seed()
            except Exception:
                self.close()
                raise

    def _seed(self):
        # A lost archive is not permission to repair, reset or partially seed
        # an old profile. Check every declared directory before starting Git.
        for pid in PROJECTS:
            try:
                os.stat(pid, dir_fd=self.fd, follow_symlinks=False)
            except FileNotFoundError:
                continue
            raise Invalid("В профиле уже есть учебные деревья. Файлы оставлены на месте.")
        chats = _initial()
        book = {"schema": 1, "active": "mayak", "projects": {}, "sampled": int(time.time())}
        for example in EXAMPLES:
            pid = example.project
            base = seed(self.path, example)
            digest = snapshot(self.fd, example, base).digest
            active = chats[pid][0]
            phase = Phase.REVIEW if pid == "mayak" else Phase.RUNNING
            active["task"] = _task(Scope(pid, active["id"]), base, digest, phase)
            book["projects"][pid] = {"base": base, "selected": active["id"], "chats": chats[pid]}
        self._write(book)

    @staticmethod
    def _current(book):
        pid = book["active"]
        row = book["projects"][pid]
        chat = next(item for item in row["chats"] if item["id"] == row["selected"])
        return Scope(pid, chat["id"]), row, chat

    def read(self) -> Desk:
        scope, current, chat = self._current(self.book)
        example = PROJECTS[scope.project]
        base = current["base"]
        tree = Tree(example.alias, base, example.executor,
                    str(self.path / scope.project / example.alias))
        try:
            snap = snapshot(self.fd, example, base)
        except (OSError, ValueError):
            snap = None
        # All chats in this project share one tree. A mismatch observed in a
        # different chat must also revoke an earlier approval for that tree.
        stale = [i for i, item in enumerate(current["chats"])
                 if item["task"] and Phase[item["task"]["phase"]] in (Phase.WAITING, Phase.REVIEW, Phase.APPROVED)
                 and (not snap or item["task"]["review"]["digest"] != snap.digest)]
        if stale:
            book = deepcopy(self.book)
            for i in stale:
                affected = book["projects"][scope.project]["chats"][i]
                affected["task"]["phase"] = Phase.STALE.name
                _say(affected, "Стенд", "Снимок изменился. Старое согласие недействительно.")
            self._write(book)
            scope, current, chat = self._current(book)
        projects = tuple(
            Project(pid, PROJECTS[pid].name, Scope(pid, data["selected"]),
                    tuple(Chat(Scope(pid, item["id"]), item["name"],
                               Phase[item["task"]["phase"]] if item["task"] else None)
                          for item in data["chats"]), PROJECTS[pid].executor.split(" · ")[0])
            for pid, data in self.book["projects"].items())
        task = None
        if chat["task"]:
            saved = chat["task"]["review"]
            key = _review(scope, base, saved["digest"], saved["task_id"])
            phase = Phase[chat["task"]["phase"]]
            checks = ()
            if (snap and snap.digest == key.digest and phase in (Phase.REVIEW, Phase.APPROVED)
                    and (snap.files[0].content, snap.files[1].content) == (example.proposed, example.test)):
                checks = example.checks
            task = Task(key, phase, checks, PLANS[scope.project] if checks else ())
        blocked = next((c["name"] for c in current["chats"] if c is not chat
                        and c["task"] and Phase[c["task"]["phase"]] in BUSY), "")
        sampled = self.book["sampled"]
        first = scope.project == "mayak"
        queued = sum(bool(c["task"] and c["task"]["phase"] == Phase.WAITING.name)
                     for c in current["chats"])
        count, checked = self.queue_samples.get(scope.project, (-1, 0))
        if count != queued or int(time.time()) - checked >= 30:
            checked = int(time.time())
            self.queue_samples[scope.project] = queued, checked
        # A new conversation can see the tree queue but has no token sample.
        usage = (
            Reading("Остаток за 5 ч", 36 if first else None, "Стенд · профиль", sampled, 3600, 100, "%"),
            Reading("Контекст", 18400 if first else 7900, "Стенд · сессия", sampled if first else sampled - 600,
                    300, 128000 if first else 64000),
            Reading("Расход", 22160 if first else None, "Стенд · токены", sampled, 3600),
        ) if scope.chat in ("invoice", "spaces") else tuple(
            Reading(label, None, "Стенд · нет события", None, 0)
            for label in ("Остаток за 5 ч", "Контекст", "Расход"))
        metrics = (Reading("В очереди", queued, "Стенд · это дерево", checked, 60), *usage)
        return Desk(projects, Chat(scope, chat["name"], task.phase if task else None),
                    tuple(Message(**m) for m in chat["messages"]), chat["draft"], metrics,
                    tree, _session(scope), task, snap, blocked)

    def _copy(self, scope, draft):
        check_text(draft)
        book = deepcopy(self.book)
        selected, row, chat = self._current(book)
        if selected != scope:
            raise Invalid(CHANGED)
        chat["draft"] = draft
        return book, row, chat

    def edit(self, scope: Scope, text: str):
        book, _, _ = self._copy(scope, text)
        if book != self.book:
            self._write(book)

    def save(self, scope: Scope, text: str):
        book, _, chat = self._copy(scope, "")
        _say(chat, "Вы", text)
        self._write(book)

    def select(self, scope: Scope, draft: str):
        book, _, _ = self._copy(self._current(self.book)[0], draft)
        if scope.project not in PROJECTS:
            raise Invalid(CHANGED)
        book["active"] = scope.project
        book["projects"][scope.project]["selected"] = scope.chat
        self._write(book)
        self.bot.discard_preview()

    def new_chat(self, name: str, draft: str):
        book, row, _ = self._copy(self._current(self.book)[0], draft)
        if any(c["name"].casefold() == name.casefold() for c in row["chats"]):
            raise Invalid("Такой чат уже есть в этом проекте.")
        row["selected"] = secrets.token_hex(8)
        row["chats"].append(_chat(row["selected"], name))
        self._write(book)
        self.bot.discard_preview()

    def rename(self, scope: Scope, name: str, draft: str):
        book, row, chat = self._copy(scope, draft)
        if any(c is not chat and c["name"].casefold() == name.casefold() for c in row["chats"]):
            raise Invalid("Такой чат уже есть в этом проекте.")
        chat["name"] = title(name)
        self._write(book)

    def submit(self, session: Session, text: str):
        self._request(session, text, waiting=False)

    def enqueue(self, session: Session, text: str):
        self._request(session, text, waiting=True)

    def _request(self, session: Session, text: str, *, waiting: bool):
        state = self.read()
        allowed = can_queue if waiting else can_submit
        if session != state.session or not allowed(state):
            raise Invalid("Проверьте выбранное дерево и активную задачу.")
        book, _, chat = self._copy(session.scope, "")
        _say(chat, "Вы", text)
        phase = Phase.WAITING if waiting else Phase.RUNNING
        chat["task"] = _task(session.scope, state.tree.base, state.snapshot.digest, phase)
        _say(chat, "Стенд", "Запрос сохранён в очереди. Запуск только вручную." if waiting
             else "Запрос записан локально. Модель не вызывается. "
                  "Можно посмотреть учебный ответ или запросить отмену.")
        self._write(book)

    def start(self, review: Review):
        state = self._assert(review, Phase.WAITING)
        if state.blocked_by or not state.snapshot or state.snapshot.digest != review.digest:
            raise Invalid("Дерево занято или снимок изменился.")
        self._transition(review, Phase.RUNNING, "Запрос запущен на стенде. Модель не вызывается.")

    def withdraw(self, review: Review):
        self._assert(review, Phase.WAITING)
        self._transition(review, Phase.CANCELLED, "Запрос снят с очереди до запуска.")

    def _assert(self, key, phase):
        state = self.read()
        if not state.task or state.task.review != key or state.task.phase != phase:
            raise Invalid(CHANGED)
        return state

    def _transition(self, key, phase, message):
        book = deepcopy(self.book)
        _, _, chat = self._current(book)
        if not chat["task"] or chat["task"]["review"] != asdict(key):
            raise Invalid(CHANGED)
        chat["task"]["phase"] = phase.name
        _say(chat, "Стенд", message)
        self._write(book)

    def cancel(self, review: Review):
        self._assert(review, Phase.RUNNING)
        self._transition(review, Phase.CANCEL_REQUESTED, "Отмена запрошена. Подтверждения пока нет.")

    def collect(self, review: Review):
        state = self.read()
        if state.task and state.task.phase == Phase.CANCEL_REQUESTED:
            self._assert(review, Phase.CANCEL_REQUESTED)
            self._transition(review, Phase.CANCELLED, "Стенд подтвердил отмену. Дерево сохранено.")
            return
        state = self._assert(review, Phase.RUNNING)
        if not state.snapshot or state.snapshot.digest != review.digest:
            self._transition(review, Phase.STALE, "Снимок изменился до получения результата.")
            return
        self._transition(review, Phase.REVIEW, "Доступен учебный снимок двух файлов. "
                         "Сверьте изменения и SHA. Файлы не изменялись при запросе.")

    def approve(self, review: Review):
        self._assert(review, Phase.REVIEW)
        self._transition(review, Phase.APPROVED, f"Одобрен учебный снимок {review.digest[:12]}. "
                         "Передача отдельно.")

    def reject(self, review: Review):
        self._assert(review, Phase.REVIEW)
        self._transition(review, Phase.REJECTED, "Правка отклонена. Оба дерева сохранены.")

    def revoke(self, review: Review):
        self._assert(review, Phase.APPROVED)
        self._transition(review, Phase.REVOKED, "Согласие отозвано. Передача закрыта.")

    def handoff(self, review: Review) -> Review:
        self._assert(review, Phase.APPROVED)
        return review


class DemoBot:
    """In-memory recipient. No model, persistent grant, clipboard or implicit input."""

    def __init__(self, source):
        self.source = source
        self.pending = None
        self.messages = {}

    def discard_preview(self):
        self.pending = None

    def preview(self, fragment: Fragment):
        self.discard_preview()
        check_text(fragment.text)
        if (not fragment.text.strip() or len(fragment.text.encode()) > 2048
                or fragment.session != self.source.read().session):
            raise Invalid("Выделите фрагмент текущего чата до 2 КиБ.")
        self.pending = fragment

    def allow_once(self, fragment: Fragment):
        pending, self.pending = self.pending, None
        if pending != fragment or fragment.session != self.source.read().session:
            raise Invalid("Предпросмотр устарел.")
        turn = BotTurn(fragment.text, "Получен только отмеченный фрагмент.", True)
        self.messages.setdefault(fragment.session, []).append(turn)

    def ask(self, session: Session, text: str):
        check_text(text)
        if not text.strip() or len(text.encode()) > 2048 or session != self.source.read().session:
            raise Invalid("Проверьте чат и введите вопрос до 2 КиБ.")
        turn = BotTurn(text, "Учебный ответ. Чтобы добавить контекст, выделите отрывок "
                       "и проверьте его в предпросмотре.", False)
        self.messages.setdefault(session, []).append(turn)

    def history(self, session: Session) -> tuple[BotTurn, ...]:
        if session != self.source.read().session:
            raise Invalid("Сменился чат.")
        return tuple(self.messages.get(session, []))

    def revoke(self):
        self.discard_preview()
        self.messages.pop(self.source.read().session, None)
