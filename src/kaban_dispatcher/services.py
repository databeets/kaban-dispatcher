"""What dispatch, held runs and outcome moves share while the program runs."""

import asyncio
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import TypedDict

from kaban_dispatcher.adapters.base import Adapter
from kaban_dispatcher.api import KabanApi
from kaban_dispatcher.backoff import Backoff
from kaban_dispatcher.config import Secrets, Settings
from kaban_dispatcher.errors import Refused, RequestError, Transient
from kaban_dispatcher.log import Log


class Where(TypedDict):
    """The board, card and run a log line or request is about."""

    board: str
    card: str
    run: str


@dataclass
class StopState:
    """Whether a stop was asked for, why, and its deadline."""

    event: asyncio.Event = field(default_factory=asyncio.Event)
    kill_now: asyncio.Event = field(default_factory=asyncio.Event)
    reason: str | None = None
    signal: str | None = None
    deadline: float | None = None
    serving: bool = False
    token_refused: bool = False
    internal_error: bool = False

    @property
    def stopping(self) -> bool:
        return self.event.is_set()


@dataclass
class Services:
    settings: Settings
    secrets: Secrets
    api: KabanApi
    log: Log
    adapter: Adapter
    stop: StopState

    def backoff(self) -> Backoff:
        timing = self.settings.timing
        return Backoff(timing.retry_initial, timing.retry_max)

    def request_failed(
        self,
        error: RequestError,
        retry_in: float | None,
        *,
        board: str | None = None,
        card: str | None = None,
        run: str | None = None,
    ) -> None:
        later = f"; trying again in {retry_in} seconds" if retry_in is not None else ""
        self.log.emit(
            "request.failed",
            f"{error.method} {error.path} failed: {error.detail}{later}",
            board=board,
            card=card,
            run=run,
            method=error.method,
            path=error.path,
            status=error.status,
            retry_in=retry_in,
        )

    async def retry[T](
        self,
        attempt: Callable[[], Awaitable[T]],
        *,
        board: str | None = None,
        card: str | None = None,
        run: str | None = None,
        read: bool = False,
    ) -> T:
        """Try until answered, waiting the retry delays after passing trouble.

        With `read`, a refusal other than 404 is passing trouble too: only a 404
        means that what was read is gone.
        """
        backoff = self.backoff()
        while True:
            try:
                return await attempt()
            except Transient as error:
                failure: RequestError = error
            except Refused as error:
                if not read or error.status == 404:
                    raise
                failure = error
            delay = backoff.next()
            self.request_failed(failure, delay, board=board, card=card, run=run)
            await asyncio.sleep(delay)

    def seconds_left(self) -> float | None:
        """Seconds to the stop deadline, or None when no stop was asked for."""
        if self.stop.deadline is None:
            return None
        return max(0.0, self.stop.deadline - time.monotonic())
