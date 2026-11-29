"""The Kaban server's HTTP API: one method per request the dispatcher makes."""

import asyncio
import contextlib
import functools
import http.client
import json
import threading
from collections.abc import Callable
from typing import Any
from urllib.parse import quote, urlsplit

from kaban_dispatcher.errors import Malformed, Refused, TokenRefused, Transient
from kaban_dispatcher.model import (
    Card,
    Identity,
    Run,
    Workflow,
    parse_board_keys,
    parse_card,
    parse_card_list,
    parse_identity,
    parse_run,
    parse_workflow,
)

_MAX_ANSWER_BYTES = 64 * 1024 * 1024
# An answer that arrives a moment after `request_timeout` is still taken, so that one
# held for exactly the time limit by something in between is not sent twice.
ANSWER_SLACK = 0.25


async def in_daemon_thread[T](work: Callable[[], T]) -> T:
    """Run blocking work in a daemon thread; a cancelled wait leaves it running."""
    loop = asyncio.get_running_loop()
    future: asyncio.Future[T] = loop.create_future()

    def settle(outcome: Callable[[], None]) -> None:
        if not future.done():
            outcome()

    def run() -> None:
        outcome: Callable[[], None]
        try:
            result = work()
        except BaseException as caught:  # handed to the loop, raised by the await
            outcome = functools.partial(future.set_exception, caught)
        else:
            outcome = functools.partial(future.set_result, result)
        with contextlib.suppress(RuntimeError):  # the loop has closed
            loop.call_soon_threadsafe(settle, outcome)

    threading.Thread(target=run, daemon=True).start()
    return await future


def connection(base_url: str, timeout: float) -> http.client.HTTPConnection:
    """A connection to the server, with no proxy, for one request."""
    split = urlsplit(base_url)
    host = split.hostname or ""
    if split.scheme == "http" and host.lower() == "localhost":
        host = "127.0.0.1"  # as the Kaban client does: never another address
    if split.scheme == "https":
        return http.client.HTTPSConnection(host, split.port, timeout=timeout)
    return http.client.HTTPConnection(host, split.port, timeout=timeout)


class KabanApi:
    def __init__(
        self,
        base_url: str,
        token: str | None,
        request_timeout: float,
        on_token_refused: Callable[[str, str], None] | None = None,
    ) -> None:
        self.base_url = base_url.rstrip("/")
        self._token = token
        self.request_timeout = request_timeout
        self._on_token_refused = on_token_refused

    # -- requests ------------------------------------------------------------

    async def boards(self) -> list[str]:
        path = "/api/v1/boards"
        return self._parsed("GET", path, parse_board_keys, await self._get(path))

    async def whoami(self) -> Identity:
        path = "/api/v1/whoami"
        answer = await self._send("GET", path, None, auth=True)
        return self._parsed("GET", path, parse_identity, answer)

    async def workflow(self, board: str) -> Workflow:
        path = f"/api/v1/boards/{_part(board)}/workflow"
        return self._parsed("GET", path, parse_workflow, await self._get(path))

    async def cards(self, board: str) -> list[Card]:
        path = f"/api/v1/boards/{_part(board)}/cards"
        return self._parsed("GET", path, parse_card_list, await self._get(path))

    async def card(self, board: str, card: str) -> dict[str, Any]:
        """The card with its body, as the server answers it."""
        path = f"/api/v1/boards/{_part(board)}/cards/{_part(card)}"
        answer = await self._get(path)
        self._parsed("GET", path, parse_card, answer)
        return answer

    async def claim(
        self, board: str, card: str, actor: str, lane_revision: int, reporter: str
    ) -> Run:
        path = f"/api/v1/boards/{_part(board)}/cards/{_part(card)}/runs"
        body = {"actor": actor, "lane_revision": lane_revision, "reporter": reporter}
        answer = await self._send("POST", path, body, auth=True)
        return self._parsed("POST", path, parse_run, answer)

    async def run(self, board: str, card: str, run: str) -> Run:
        path = self._run_path(board, card, run)
        return self._parsed("GET", path, parse_run, await self._get(path))

    async def report(
        self,
        board: str,
        card: str,
        run: str,
        actor: str,
        state: str,
        note: str | None,
        *,
        cost_usd: float | None = None,
        question: str | None = None,
    ) -> Run:
        path = self._run_path(board, card, run) + "/report"
        body: dict[str, Any] = {"actor": actor, "state": state}
        if state != "running":
            if note is not None:
                body["note"] = note
            if cost_usd is not None:
                body["cost_usd"] = cost_usd
            if question is not None:
                body["question"] = question
        answer = await self._send("POST", path, body, auth=True)
        return self._parsed("POST", path, parse_run, answer)

    async def move(
        self, board: str, card: str, actor: str, lane: str, lane_revision: int
    ) -> dict[str, Any]:
        path = f"/api/v1/boards/{_part(board)}/cards/{_part(card)}/move"
        body = {"lane": lane, "actor": actor, "lane_revision": lane_revision}
        return await self._send("POST", path, body, auth=True)

    async def set_card_eta(
        self,
        board: str,
        card: str,
        actor: str,
        *,
        eta: str | None = None,
        eta_status: str | None = None,
        eta_note: str | None = None,
    ) -> dict[str, Any]:
        path = f"/api/v1/boards/{_part(board)}/cards/{_part(card)}/eta"
        body: dict[str, Any] = {
            "actor": actor,
            "eta": eta,
            "eta_status": eta_status,
            "eta_note": eta_note,
        }
        return await self._send("PUT", path, body, auth=True)

    # -- plumbing ------------------------------------------------------------

    @staticmethod
    def _run_path(board: str, card: str, run: str) -> str:
        return f"/api/v1/boards/{_part(board)}/cards/{_part(card)}/runs/{_part(run)}"

    def _parsed[T](
        self, method: str, path: str, parse: Callable[[Any], T], answer: Any
    ) -> T:
        try:
            return parse(answer)
        except Malformed as error:
            raise Transient(method, path, 200, str(error)) from None

    async def _get(self, path: str) -> dict[str, Any]:
        return await self._send("GET", path, None, auth=False)

    async def _send(
        self, method: str, path: str, body: dict[str, Any] | None, *, auth: bool
    ) -> dict[str, Any]:
        token = self._token if auth else None
        try:
            status, answer = await asyncio.wait_for(
                in_daemon_thread(lambda: self._exchange(method, path, body, token)),
                timeout=self.request_timeout + ANSWER_SLACK,
            )
        except TimeoutError:
            raise Transient(method, path, None, "no answer in time") from None
        if status == 401:
            if self._on_token_refused is not None:
                self._on_token_refused(method, path)
            raise TokenRefused(method, path, 401, "token refused")
        if status in (408, 429) or status >= 500:  # come back later: passing trouble
            raise Transient(method, path, status, f"answered {status}")
        if not isinstance(answer, dict):
            raise Transient(method, path, status, "the answer is not a JSON object")
        if 200 <= status < 300:
            return answer
        if 400 <= status < 500:
            raise Refused(method, path, status, answer)
        raise Transient(method, path, status, f"answered {status}")

    def _exchange(
        self, method: str, path: str, body: dict[str, Any] | None, token: str | None
    ) -> tuple[int, Any]:
        """One blocking request: the status and the parsed answer (None if not JSON)."""
        headers = {"Accept": "application/json", "Connection": "close"}
        data = None
        if body is not None:
            data = json.dumps(body).encode("utf-8")
            headers["Content-Type"] = "application/json"
        if token is not None:
            headers["Authorization"] = f"Bearer {token}"
        conn = connection(self.base_url, self.request_timeout + ANSWER_SLACK)
        try:
            conn.request(method, path, body=data, headers=headers)
            response = conn.getresponse()
            raw = response.read(_MAX_ANSWER_BYTES)
            status = response.status
        except (OSError, http.client.HTTPException) as error:
            raise Transient(method, path, None, type(error).__name__) from None
        finally:
            conn.close()
        if status == 401:
            return status, {}
        try:
            return status, json.loads(raw)
        except ValueError:
            return status, None


def _part(text: str) -> str:
    return quote(text, safe="")
