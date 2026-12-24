from typing import TYPE_CHECKING, Any, Protocol

if TYPE_CHECKING:
    from .policy import Grant


class GrantReader(Protocol):
    def grant(self, principal: str) -> 'Grant | None': ...


class GuestChannel(Protocol):
    def request(self, message: dict[str, Any], payload: bytes | None = None) -> tuple[dict[str, Any], bytes]: ...
