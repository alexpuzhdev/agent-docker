from typing import TYPE_CHECKING, Protocol

if TYPE_CHECKING:
    from .policy import Grant


class GrantReader(Protocol):
    def grant(self, principal: str) -> 'Grant | None': ...
