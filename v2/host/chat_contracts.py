from __future__ import annotations

from contextlib import AbstractContextManager
from pathlib import Path
from typing import TYPE_CHECKING, Any, Protocol, TypedDict

if TYPE_CHECKING:
    from .git_projects import Project, StoreStatus
    from .git_projection import Gate


class Catalog(Protocol):
    vm_state: Path
    lock_path: Path
    chat_file: Path
    manifest_path: Path
    public: Path
    VERSION: int

    @property
    def legacy_config(self) -> Path: ...
    def exists(self) -> bool: ...
    def load(self) -> list[Project]: ...
    def save(self, projects: list[Project]) -> None: ...
    def find(self, projects: list[Project], alias: str) -> Project: ...
    def chat(self) -> dict[str, Any]: ...
    def fingerprint(self, project: Project) -> str: ...
    def active(self, projects: list[Project] | None = None,
               state: dict[str, Any] | None = None) -> list[Project]: ...
    def entries(self) -> list[tuple[Project, StoreStatus, bool, bool]]: ...
    def published_view(self, store: str) -> str | None: ...
    def store_private(self, store: str) -> Path: ...
    def write_manifest(self) -> None: ...
    def authorize_receive(self, store: str, alias: str) -> Path: ...


class Claims(Protocol):
    def locked(self) -> AbstractContextManager[None]: ...
    def check(self, projects: list[Project]) -> None: ...


class OriginOptions(TypedDict, total=False):
    projectionGate: bool


class SnapshotOrigin(OriginOptions):
    vm: str
    store: str
    profile: str


class SnapshotOptions(TypedDict, total=False):
    approval: dict[str, Any]


class SnapshotRecord(SnapshotOptions):
    store: str
    origin: SnapshotOrigin
    access: dict[str, Any]


class SnapshotCatalog(Catalog, Protocol):
    private: Path
    disabled_flag: Path
    LIMIT: int

    def store_public(self, store: str) -> Path: ...
    def snapshots(self) -> dict[str, SnapshotRecord]: ...
    def snapshot_gate(self, origin: SnapshotOrigin) -> Gate: ...
    def snapshot_approved(self, record: SnapshotRecord) -> bool: ...


class SnapshotGit(Protocol):
    def heads(self, path: Path) -> dict[str, str]: ...
    def copy(self, source: Path, destination: Path, refs: dict[str, str]) -> None: ...
