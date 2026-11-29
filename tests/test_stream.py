"""The event stream: the parser, silence, and the supervisor's reconnects."""

import asyncio
import io
import json
import time
from typing import Any

from kaban_dispatcher.backoff import Backoff
from kaban_dispatcher.log import Log
from kaban_dispatcher.stream import (
    STREAM_PATH,
    Lost,
    Message,
    SseParser,
    StreamItem,
    StreamReader,
    StreamSupervisor,
    event_of,
)
from tests.fake_kaban import FakeKaban, Request, Respond


def feed(text: str) -> list[Message]:
    parser = SseParser()
    messages = []
    for line in text.splitlines(keepends=True):
        message = parser.feed(line)
        if message is not None:
            messages.append(message)
    return messages


def test_parser_and_forwarded_events() -> None:
    first = {"kind": "card.moved", "board": "build", "card": "task-0001"}
    second = {"kind": "run.changed", "board": "build", "card": "task-0001"}
    text = (
        ": open\n\n"
        'event: stream.ping\ndata: {"kind": "stream.ping"}\n\n'
        f"event: card.moved\nid: 1\ndata: {json.dumps(first)}\n\n"
        ": a comment\n"
        "event: card.commented\ndata: {}\n\n"
        'event: card.eta\ndata: {"kind": "card.eta", "board": "build", '
        '"card": "task-0001", "eta_status": "on-track"}\n\n'
        "event: run.changed\r\nid: 2\r\n"
        'data: {"kind": "run.changed",\r\ndata: "board": "build",\r\n'
        'data: "card": "task-0001"}\r\n\r\n'
    )
    messages = feed(text)
    assert [m.event for m in messages] == [
        "stream.ping",
        "card.moved",
        "card.commented",
        "card.eta",
        "run.changed",
    ]
    assert messages[4].data.count("\n") == 2
    events = [event for m in messages if (event := event_of(m)) is not None]
    assert events == [first, second]


def test_silent_stream_is_lost_within_the_limit(kaban: FakeKaban) -> None:
    kaban.stream_silent = True
    items: list[StreamItem] = []
    began = time.monotonic()
    reader = StreamReader(kaban.url, 2, 1, items.append)
    reader.start()
    deadline = time.monotonic() + 3
    while not any(isinstance(item, Lost) for item in items):
        assert time.monotonic() < deadline
        time.sleep(0.02)
    assert time.monotonic() - began < 1.5
    assert Lost("silent") in items


def test_closed_stream(kaban: FakeKaban) -> None:
    items: list[StreamItem] = []
    StreamReader(kaban.url, 2, 5, items.append).start()
    time.sleep(0.3)
    kaban.close_streams()
    deadline = time.monotonic() + 3
    while Lost("closed") not in items:
        assert time.monotonic() < deadline
        time.sleep(0.02)


def test_reconnects_with_growing_delays(kaban: FakeKaban) -> None:
    refuse_until = [0.0]

    def hook(request: Request) -> Respond | None:
        if request.path == STREAM_PATH and time.monotonic() < refuse_until[0]:
            return Respond(503, {"error": "not now"})
        return None

    kaban.hook = hook
    connected: list[bool] = []
    events: list[tuple[str, dict[str, Any]]] = []
    stream = io.StringIO()

    async def main() -> None:
        supervisor = StreamSupervisor(
            kaban.url,
            2,
            5,
            Backoff(0.2, 0.8),
            Log(stream),
            connected.append,
            lambda kind, event: events.append((kind, event)),
        )
        task = asyncio.create_task(supervisor.run())
        while not connected:
            await asyncio.sleep(0.02)
        refuse_until[0] = time.monotonic() + 2.5
        kaban.close_streams()
        while len(connected) < 2:
            await asyncio.sleep(0.02)
        kaban.create_board("build")
        kaban.create_card("build")
        while not events:
            await asyncio.sleep(0.02)
        task.cancel()

    asyncio.run(asyncio.wait_for(main(), 10))
    assert connected == [True, False]
    attempts = [r.at for r in kaban.seen("GET", STREAM_PATH)]
    gaps = [
        later - earlier
        for earlier, later in zip(attempts[1:], attempts[2:], strict=False)
    ]
    # Delays after the loss: 0.2, 0.4, 0.8, 0.8, ... until the refusals end.
    assert 4 <= len(attempts) <= 8
    assert all(gap >= 0.15 for gap in gaps)
    assert all(gap <= 0.8 + 0.3 for gap in gaps)
    assert gaps[1] > gaps[0]
    lines = [json.loads(line) for line in stream.getvalue().splitlines()]
    assert [line["event"] for line in lines].count("stream.connected") == 2
    assert any(line["event"] == "stream.lost" for line in lines)
    assert events[0][0] == "card.moved"
