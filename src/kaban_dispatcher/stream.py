"""The event stream: a minimal server-sent events reader and its supervisor."""

import asyncio
import contextlib
import http.client
import json
import socket
import threading
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from kaban_dispatcher.api import connection
from kaban_dispatcher.backoff import Backoff
from kaban_dispatcher.log import Log

STREAM_PATH = "/api/v1/events/stream"
FORWARDED = (
    "card.moved",
    "card.updated",
    "workflow.replaced",
    "run.changed",
    "board.deleted",
)
_MAX_LINE = 4 * 1024 * 1024


@dataclass(frozen=True)
class Message:
    event: str
    data: str
    id: str | None


class SseParser:
    """Turns lines of a server-sent events stream into messages."""

    def __init__(self) -> None:
        self._event = ""
        self._data: list[str] = []
        self._id: str | None = None

    def feed(self, line: str) -> Message | None:
        line = line.rstrip("\n").rstrip("\r")
        if line == "":
            message = None
            if self._data:
                message = Message(
                    self._event or "message", "\n".join(self._data), self._id
                )
            self._event, self._data, self._id = "", [], None
            return message
        if line.startswith(":"):
            return None
        field, _, value = line.partition(":")
        value = value.removeprefix(" ")
        if field == "event":
            self._event = value
        elif field == "data":
            self._data.append(value)
        elif field == "id":
            self._id = value
        return None


# What the reader thread hands to the loop.
@dataclass(frozen=True)
class Connected:
    pass


@dataclass(frozen=True)
class Failed:
    """The stream request was not answered with an open stream."""

    status: int | None
    detail: str


@dataclass(frozen=True)
class Lost:
    reason: str  # closed, error or silent


@dataclass(frozen=True)
class Received:
    message: Message


type StreamItem = Connected | Failed | Lost | Received


class StreamReader:
    """One connection to the stream, read in its own thread."""

    def __init__(
        self,
        base_url: str,
        request_timeout: float,
        silence: float,
        put: Callable[[StreamItem], None],
    ) -> None:
        self._base_url = base_url
        self._request_timeout = request_timeout
        self._silence = silence
        self._put = put
        self._sock: socket.socket | None = None
        self._closed = threading.Event()

    def start(self) -> None:
        threading.Thread(target=self._run, daemon=True).start()

    def close(self) -> None:
        """End the connection; the thread then ends on its own."""
        self._closed.set()
        sock = self._sock
        if sock is not None:
            with contextlib.suppress(OSError):
                sock.shutdown(socket.SHUT_RDWR)

    def _run(self) -> None:
        conn = connection(self._base_url, self._request_timeout)
        try:
            self._read(conn)
        finally:
            conn.close()

    def _read(self, conn: http.client.HTTPConnection) -> None:
        try:
            conn.request("GET", STREAM_PATH, headers={"Accept": "text/event-stream"})
            # Kept here: the connection lets go of its socket once the answer
            # says it will close, but the answer is still read through it.
            self._sock = conn.sock
            if self._closed.is_set():
                return
            response = conn.getresponse()
        except TimeoutError:
            self._put(Failed(None, "no answer in time"))
            return
        except (OSError, http.client.HTTPException) as error:
            self._put(Failed(None, type(error).__name__))
            return
        if response.status != 200:
            self._put(Failed(response.status, f"answered {response.status}"))
            return
        if self._sock is not None:
            self._sock.settimeout(self._silence)
        self._put(Connected())
        parser = SseParser()
        try:
            while not self._closed.is_set():
                line = response.readline(_MAX_LINE)
                if not line:
                    self._put(Lost("closed"))
                    return
                message = parser.feed(line.decode("utf-8", "replace"))
                if message is not None:
                    self._put(Received(message))
        except TimeoutError:
            self._put(Lost("silent"))
        except OSError, http.client.HTTPException, ValueError:
            self._put(Lost("error"))


def event_of(message: Message) -> dict[str, Any] | None:
    """The event a message carries, or None for pings and other messages."""
    if message.event not in FORWARDED:
        return None
    try:
        data = json.loads(message.data)
    except ValueError:
        return None
    return data if isinstance(data, dict) else None


class StreamSupervisor:
    """Keeps one stream connection open, reconnecting with growing delays."""

    def __init__(
        self,
        base_url: str,
        request_timeout: float,
        silence: float,
        backoff: Backoff,
        log: Log,
        on_connected: Callable[[bool], None],
        on_event: Callable[[str, dict[str, Any]], None],
    ) -> None:
        self._base_url = base_url
        self._request_timeout = request_timeout
        self._silence = silence
        self._backoff = backoff
        self._log = log
        self._on_connected = on_connected
        self._on_event = on_event
        self._reader: StreamReader | None = None

    def close(self) -> None:
        if self._reader is not None:
            self._reader.close()

    async def run(self) -> None:
        loop = asyncio.get_running_loop()
        first = True
        try:
            while True:
                queue: asyncio.Queue[StreamItem] = asyncio.Queue()

                def put(
                    item: StreamItem, queue: asyncio.Queue[StreamItem] = queue
                ) -> None:
                    loop.call_soon_threadsafe(queue.put_nowait, item)

                self._reader = StreamReader(
                    self._base_url, self._request_timeout, self._silence, put
                )
                self._reader.start()
                delay = await self._follow(queue, first)
                first = False
                await asyncio.sleep(delay)
        finally:
            self.close()

    async def _follow(self, queue: asyncio.Queue[StreamItem], first: bool) -> float:
        """Handle one connection's items until it ends; return the delay to wait."""
        while True:
            item = await queue.get()
            match item:
                case Connected():
                    self._backoff.reset()
                    self._log.emit("stream.connected", "connected to the event stream")
                    self._on_connected(first)
                case Received(message):
                    event = event_of(message)
                    if event is not None:
                        self._on_event(message.event, event)
                case Failed(status, detail):
                    delay = self._backoff.next()
                    self._log.emit(
                        "request.failed",
                        f"the event stream could not be opened ({detail}); "
                        f"trying again in {delay} seconds",
                        method="GET",
                        path=STREAM_PATH,
                        status=status,
                        retry_in=delay,
                    )
                    return delay
                case Lost(reason):
                    delay = self._backoff.next()
                    self._log.emit(
                        "stream.lost",
                        f"the event stream was lost ({reason}); "
                        f"reconnecting in {delay} seconds",
                        reason=reason,
                    )
                    return delay
