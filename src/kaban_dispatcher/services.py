"""What dispatch, held runs and outcome moves share while the program runs."""

import asyncio
import time
from collections.abc import Awaitable, Callable, Hashable
from dataclasses import dataclass, field
from typing import TypedDict

from kaban_dispatcher.adapters.base import Adapter
from kaban_dispatcher.api import KabanApi
from kaban_dispatcher.backoff import Backoff
from kaban_dispatcher.config import Secrets, Settings
from kaban_dispatcher.errors import ReadRefused, Refused, RequestError, Transient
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
    ) -> T:
        """Try until answered, waiting the retry delays after passing trouble."""
        backoff = self.backoff()
        while True:
            try:
                return await attempt()
            except Transient as error:
                delay = backoff.next()
                self.request_failed(error, delay, board=board, card=card, run=run)
                await asyncio.sleep(delay)

    async def read[T](
        self,
        attempt: Callable[[], Awaitable[T]],
        *,
        board: str | None = None,
        card: str | None = None,
        run: str | None = None,
        once: Hashable | None = None,
    ) -> T | None:
        """A read: retried on passing trouble, None for a 404 (gone).

        Any other refusal is logged once as `request.failed` and raised as
        `ReadRefused`: it is not retried within this step.
        """
        try:
            return await self.retry(attempt, board=board, card=card, run=run)
        except Refused as error:
            if error.status == 404:
                return None
            if once is None or self.log.once(("read-refused", once)):
                self.request_failed(error, None, board=board, card=card, run=run)
            raise ReadRefused(error) from None

    def seconds_left(self) -> float | None:
        """Seconds to the stop deadline, or None when no stop was asked for."""
        if self.stop.deadline is None:
            return None
        return max(0.0, self.stop.deadline - time.monotonic())
