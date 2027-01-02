"""In-process Desktop ports and immutable snapshots. No GTK, transport or CLI parsing."""

from __future__ import annotations

from dataclasses import dataclass
from enum import Enum, auto
from typing import Protocol


@dataclass(frozen=True)
class Scope:
    project: str
    chat: str


@dataclass(frozen=True)
class Session:
    scope: Scope
    session_id: str
    generation: int

    def __post_init__(self):
        # A bool would otherwise compare equal to generation 0 or 1.
        if type(self.generation) is not int:
            raise TypeError("Expected an integer session generation.")


@dataclass(frozen=True)
class Chat:
    scope: Scope
    name: str
    phase: Phase | None = None


@dataclass(frozen=True)
class Project:
    key: str
    name: str
    selected: Scope
    chats: tuple[Chat, ...]
    agent: str = ""


@dataclass(frozen=True)
class Message:
    author: str
    text: str
    at: str


@dataclass(frozen=True)
class Tree:
    alias: str
    base: str
    executor: str
    location: str


@dataclass(frozen=True)
class File:
    name: str
    content: str
    patch: str
    untracked: bool


@dataclass(frozen=True)
class Snapshot:
    digest: str
    files: tuple[File, ...]


class Phase(Enum):
    WAITING = auto()
    RUNNING = auto()
    CANCEL_REQUESTED = auto()
    CANCELLED = auto()
    REVIEW = auto()
    REJECTED = auto()
    APPROVED = auto()
    REVOKED = auto()
    STALE = auto()


@dataclass(frozen=True)
class Review:
    session: Session
    task_id: str
    alias: str
    base: str
    executor: str
    digest: str


@dataclass(frozen=True)
class Task:
    review: Review
    phase: Phase
    checks: tuple[str, ...] = ()
    plan: tuple[str, ...] = ()


@dataclass(frozen=True)
class Reading:
    label: str
    value: int | None
    source: str
    sampled: int | None
    ttl: int
    total: int | None = None
    unit: str = ""


@dataclass(frozen=True)
class Desk:
    projects: tuple[Project, ...]
    current: Chat
    messages: tuple[Message, ...]
    draft: str
    metrics: tuple[Reading, ...]
    tree: Tree | None = None
    session: Session | None = None
    task: Task | None = None
    snapshot: Snapshot | None = None
    blocked_by: str = ""


def can_submit(desk: Desk) -> bool:
    return bool(desk.session and desk.snapshot and not desk.blocked_by
                and (not desk.task or desk.task.phase not in
                     (Phase.WAITING, Phase.RUNNING, Phase.CANCEL_REQUESTED, Phase.REVIEW)))


def can_queue(desk: Desk) -> bool:
    """Holding a request is separate from starting a writer."""
    return bool(desk.session and desk.snapshot and desk.blocked_by
                and (not desk.task or desk.task.phase not in
                     (Phase.WAITING, Phase.RUNNING, Phase.CANCEL_REQUESTED, Phase.REVIEW)))


class Notebook(Protocol):
    def read(self) -> Desk: ...
    def edit(self, scope: Scope, text: str) -> None: ...
    def save(self, scope: Scope, text: str) -> None: ...
    def select(self, scope: Scope, draft: str) -> None: ...
    def new_chat(self, name: str, draft: str) -> None: ...
    def rename(self, scope: Scope, name: str, draft: str) -> None: ...


class Tasks(Protocol):
    def submit(self, session: Session, text: str) -> None: ...
    def enqueue(self, session: Session, text: str) -> None: ...
    def start(self, review: Review) -> None: ...
    def withdraw(self, review: Review) -> None: ...
    def cancel(self, review: Review) -> None: ...
    def collect(self, review: Review) -> None: ...
    def approve(self, review: Review) -> None: ...
    def reject(self, review: Review) -> None: ...
    def revoke(self, review: Review) -> None: ...
    def handoff(self, review: Review) -> Review: ...


@dataclass(frozen=True)
class Fragment:
    session: Session
    text: str


@dataclass(frozen=True)
class BotTurn:
    text: str
    reply: str
    from_selection: bool


class Bot(Protocol):
    def ask(self, session: Session, text: str) -> None: ...
    def preview(self, fragment: Fragment) -> None: ...
    def discard_preview(self) -> None: ...
    def allow_once(self, fragment: Fragment) -> None: ...
    def revoke(self) -> None: ...
    def history(self, session: Session) -> tuple[BotTurn, ...]: ...


class Terminal(Protocol):
    """Attach to an existing identity. Deliberately no open, create, shell or cancel."""

    def supports(self, session: Session | None) -> bool: ...
    def attach(self, session: Session) -> None: ...
    def detach(self) -> None: ...
