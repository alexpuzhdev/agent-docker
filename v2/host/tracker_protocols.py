from pathlib import Path
from typing import Any, Protocol


class CardReader(Protocol):
    def read(self, card_id: int) -> dict[str, Any]: ...


class ProfileWriter(Protocol):
    def configure(self, settings: Path, token: str) -> None: ...
