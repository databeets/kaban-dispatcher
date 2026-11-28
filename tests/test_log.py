"""The log: one JSON object per line, the event table, the file, no tokens."""

import io
import json
import re
import stat
from pathlib import Path
from typing import Any

import pytest

from kaban_dispatcher.log import EVENTS, Log, timestamp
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
