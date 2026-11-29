"""What can go wrong with a request to the server."""

from typing import Any


class RequestError(Exception):
    def __init__(self, method: str, path: str, status: int | None, detail: str) -> None:
        super().__init__(f"{method} {path}: {detail}")
        self.method = method
        self.path = path
        self.status = status
        self.detail = detail


class Transient(RequestError):
    """Passing trouble: no connection, no answer in time, a 5xx, or not JSON."""


class TokenRefused(RequestError):
    """The server answered 401."""


class Refused(RequestError):
    """Any other 4xx answer. `body` is the answer's JSON object."""

    def __init__(
        self, method: str, path: str, status: int, body: dict[str, Any]
    ) -> None:
        super().__init__(method, path, status, f"refused with {status}")
        self.body = body

    @property
    def reason(self) -> str | None:
        reason = self.body.get("reason")
        return reason if isinstance(reason, str) else None


class ReadRefused(Exception):
    """A read the server refused with a status that is not passing trouble (not
    404, which has its own meanings). It was logged once and is not retried."""

    def __init__(self, error: Refused) -> None:
        super().__init__(f"{error.method} {error.path}: refused with {error.status}")
        self.status = error.status


class Malformed(ValueError):
    """An answer without the keys the dispatcher reads; the API makes it `Transient`."""
