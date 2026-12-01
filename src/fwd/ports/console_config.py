"""Contract between the loopback transport and the private configuration editor."""

from collections.abc import Callable
from dataclasses import dataclass
from http import HTTPStatus


@dataclass(frozen=True)
class ConfigReply:
    status: HTTPStatus
    data: dict[str, object]
    after_send: Callable[[bool], None] | None = None


class ConsoleConfigError(Exception):
    """A safe HTTP error contract."""

    def __init__(self, status: HTTPStatus, code: str, message: str) -> None:
        super().__init__(message)
        self.status = status
        self.code = code
