"""Pure Russian presentation for a Desktop snapshot."""

from dataclasses import dataclass
from datetime import datetime

from desk_model import Phase, Reading, Review

PHASE = {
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
            f"Задача {key.task_id}\nБаза Git  {key.base}\nSHA-256 снимка  {key.digest}")


def changes(patch: str) -> tuple[int, int]:
    lines = patch.splitlines()[2:]
    return sum(line.startswith("+") for line in lines), sum(line.startswith("-") for line in lines)
