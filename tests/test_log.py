"""The log: one JSON object per line, the event table, the file, no tokens."""

import io
import json
import re
import stat
from collections.abc import Collection
from pathlib import Path
from typing import Any, cast

import pytest

from kaban_dispatcher.dispatch import Dispatcher
from kaban_dispatcher.log import DEFAULT_DEDUP_LIMIT, EVENTS, BoundedSet, Log, timestamp
from kaban_dispatcher.services import Services
from tests.conftest import make_token

COMMON = ("at", "level", "event", "board", "card", "run", "message")
AT = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}\.[0-9]{3}Z")


def lines_of(stream: io.StringIO) -> list[dict[str, object]]:
    return [json.loads(line) for line in stream.getvalue().splitlines()]


@pytest.mark.parametrize("event", sorted(EVENTS))
def test_keys_of_every_event(event: str) -> None:
    stream = io.StringIO()
    level, extra = EVENTS[event]
    values: dict[str, Any] = dict.fromkeys(extra, 1)
    Log(stream).emit(event, "text", **values)
    (line,) = lines_of(stream)
    assert list(line) == [*COMMON, *extra]
    assert line["level"] == level
    assert AT.fullmatch(str(line["at"]))


def test_levels_of_the_table() -> None:
    assert EVENTS["board.skipped"][0] == "warn"
    assert EVENTS["request.failed"][0] == "warn"
    assert EVENTS["token.refused"][0] == "error"
    assert EVENTS["run.unreported"][0] == "error"
    assert EVENTS["check.problem"][0] == "error"
    assert EVENTS["move.refused"][0] == "warn"


def test_unknown_keys_are_a_bug() -> None:
    with pytest.raises(ValueError):
        Log(io.StringIO()).emit("sweep.started", "x", trigger="start", extra=1)


def test_timestamp_pattern() -> None:
    assert AT.fullmatch(timestamp())


def test_appends_to_an_existing_file(tmp_path: Path) -> None:
    path = tmp_path / "d.log"
    path.write_text('{"earlier": true}\n')
    stream = io.StringIO()
    log = Log(stream)
    log.open_file(path)
    log.emit("sweep.started", "one", trigger="start")
    log.emit("sweep.finished", "two", claimed=0)
    log.close()
    text = path.read_text().splitlines()
    assert text[0] == '{"earlier": true}'
    assert text[1:] == stream.getvalue().splitlines()


def test_new_file_is_private(tmp_path: Path) -> None:
    path = tmp_path / "d.log"
    log = Log(io.StringIO())
    log.open_file(path)
    log.emit("server.reachable", "ok")
    log.close()
    assert stat.S_IMODE(path.stat().st_mode) == 0o600


def test_tokens_are_hidden_everywhere(tmp_path: Path) -> None:
    token = make_token()
    stream = io.StringIO()
    log = Log(stream)
    log.open_file(tmp_path / "d.log")
    log.emit("card.skipped", f"skill {token}", board="build", skill=token)
    log.close()
    for text in (stream.getvalue(), (tmp_path / "d.log").read_text()):
        assert token not in text
        assert token[6:] not in text
        assert "kaban_[hidden]" in text


def test_once() -> None:
    log = Log(io.StringIO())
    key = ("card.skipped", "build", "task-0001", 2, "has-run")
    assert log.once(key)
    assert not log.once(key)
    assert log.once(("card.skipped", "build", "task-0001", 4, "has-run"))


def test_bounded_set_fifo_eviction_and_collection_semantics() -> None:
    with pytest.raises(ValueError):
        BoundedSet(0)

    items: BoundedSet[str] = BoundedSet(3)
    assert isinstance(items, Collection)
    assert items.max_size == 3

    items.add("a")
    items.add("b")
    items.add("c")
    assert len(items) == 3
    assert list(items) == ["a", "b", "c"]
    assert "a" in items and "z" not in items

    # Re-adding an existing item is a no-op and preserves FIFO order.
    items.add("a")
    assert list(items) == ["a", "b", "c"]

    # Adding a 4th item evicts the oldest ("a").
    items.add("d")
    assert len(items) == 3
    assert "a" not in items
    assert list(items) == ["b", "c", "d"]

    # Discard frees room without evicting on the next add.
    items.discard("c")
    items.discard("missing")
    assert list(items) == ["b", "d"]
    items.add("e")
    assert list(items) == ["b", "d", "e"]

    items.clear()
    assert len(items) == 0
    assert list(items) == []


def test_log_once_bounds_memory_with_fifo_eviction() -> None:
    log = Log(io.StringIO(), once_limit=3)
    assert log.once("k1") is True
    assert log.once("k2") is True
    assert log.once("k3") is True
    assert log.once("k1") is False
    # Adding k4 evicts k1 so k1 can be seen again while k2..k4 stay deduplicated.
    assert log.once("k4") is True
    assert log.once("k2") is False
    assert log.once("k3") is False
    assert log.once("k4") is False
    assert log.once("k1") is True
    log.forget("k1")
    assert log.once("k1") is True


def test_dispatcher_dedup_sets_are_bounded() -> None:
    dispatcher = Dispatcher(cast(Services, None))
    for attr in ("attempted", "given_up", "caught_up", "lost_reported"):
        dedup = getattr(dispatcher, attr)
        assert isinstance(dedup, BoundedSet), attr
        assert dedup.max_size == DEFAULT_DEDUP_LIMIT
