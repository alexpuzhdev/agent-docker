"""Pure Russian presentation for a Desktop snapshot."""

from dataclasses import dataclass
from datetime import datetime
from itertools import groupby

from desk_model import Desk, Message, Phase, Reading, Review

PHASE = {
    Phase.WAITING: "В очереди",
    Phase.RUNNING: "В работе",
    Phase.CANCEL_REQUESTED: "Отмена запрошена",
    Phase.CANCELLED: "Отмена подтверждена",
    Phase.REVIEW: "На проверке",
    Phase.REJECTED: "Отклонено",
    Phase.APPROVED: "Снимок одобрен",
    Phase.REVOKED: "Согласие отозвано",
    Phase.STALE: "Снимок изменён",
}


@dataclass(frozen=True)
class Gauge:
    value: str
    detail: str
    fraction: float | None = None
    stale: bool = False


@dataclass(frozen=True)
class Turn:
    author: str
    visible: tuple[Message, ...]
    events: tuple[Message, ...] = ()


def timeline(page: tuple[Message, ...]) -> tuple[Turn, ...]:
    """Only collapse consecutive stand updates. Keep the latest state visible."""
    result = []
    for author, rows in groupby(page, key=lambda message: message.author):
        items = tuple(rows)
        if author == "Стенд":
            result.append(Turn(author, items[-1:], items[:-1]))
        else:
            result.append(Turn(author, items))
    return tuple(result)


def gauge(row: Reading, now: int) -> Gauge:
    if (row.sampled is None or row.value is None or row.value < 0 or row.sampled > now
            or row.ttl <= 0 or (row.total is not None and (row.total <= 0 or row.value > row.total))):
        return Gauge("Нет данных", row.source)
    stamp = datetime.fromtimestamp(row.sampled).strftime("%H:%M")
    detail = f"{row.source} · {stamp}"
    if now - row.sampled >= row.ttl:
        return Gauge("Устарело", detail, stale=True)
    value = f"{row.value:,}".replace(",", " ")
    if row.total is not None and row.unit != "%":
        value += f" / {row.total:,}".replace(",", " ")
    return Gauge(value + row.unit, detail, row.value / row.total if row.total else None)


def review_text(key: Review) -> str:
    scope = key.session.scope
    return (f"Проект {scope.project}  ·  Чат {scope.chat}\n"
            f"Дерево {key.alias}  ·  {key.executor}\n"
            f"Сессия {key.session.session_id}  ·  Поколение {key.session.generation}\n"
            f"Задача {key.task_id}\nБаза Git  {key.base}\nSHA-256 снимка\n{key.digest}")


def changes(patch: str) -> tuple[int, int]:
    lines = patch.splitlines()[2:]
    return sum(line.startswith("+") for line in lines), sum(line.startswith("-") for line in lines)


def age(row: Reading, now: int) -> str:
    if row.value is None or row.sampled is None or row.sampled > now:
        return "нет замера"
    elapsed = now - row.sampled
    if elapsed < 60:
        return "только что"
    if elapsed < 3600:
        return f"{elapsed // 60} мин назад"
    if elapsed < 86400:
        return f"{elapsed // 3600} ч назад"
    return f"{elapsed // 86400} дн. назад"


def overview(desk: Desk, now: int) -> str:
    if not desk.session:
        return "Агент не подключён"
    rows = {r.label: r for r in desk.metrics}
    pieces = []
    for name, lookup in (("Контекст", "Контекст"), ("Лимит", "Остаток за 5 ч")):
        metric = gauge(rows[lookup], now) if lookup in rows else None
        if metric is None or metric.fraction is None:
            val = "устарел" if metric and metric.stale else "—"
        else:
            val = f"{round(metric.fraction * 100)}%"
        pieces.append(f"{name} {val}")
    return "   ·   ".join(pieces)


def new_title(desk: Desk) -> str:
    project = next(p for p in desk.projects if p.key == desk.current.scope.project)
    taken = {item.name.casefold() for item in project.chats}
    title = "Новая задача"
    number = 1
    while title.casefold() in taken:
        number += 1
        title = f"Новая задача {number}"
    return title


def scope_status(desk: Desk) -> str:
    if not desk.tree:
        return "Дерево не подключено"
    if not desk.snapshot:
        return "Состояние файлов неизвестно"
    return ("Есть изменения" if any(f.patch or f.untracked for f in desk.snapshot.files)
            else "Нет изменений в проверенных файлах")


def prompt_hint(desk: Desk, notes: bool) -> str:
    if notes or not desk.session:
        return "Напишите заметку для этого чата…"
    if not desk.snapshot:
        return "Пока файлы недоступны, можно сохранить заметку…"
    if desk.task:
        phase = desk.task.phase
        if phase == Phase.REVIEW:
            return "После проверки можно отправить новый запрос…"
        if phase in (Phase.WAITING, Phase.RUNNING, Phase.CANCEL_REQUESTED):
            return "Подготовьте следующий запрос…"
    return "Опишите задачу…" if not desk.messages else "Уточните задачу или задайте вопрос…"
