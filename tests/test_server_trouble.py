"""Trouble with the server: away, slow, failing; no busy loop, nothing killed."""

import time

from tests.conftest import Folder, wait_for
from tests.fake_kaban import FakeKaban, HoldAnswer, Request, Respond
from tests.test_dispatch import quiet, started
from tests.test_stop import running


def test_the_server_stops_during_a_run(build: FakeKaban, folder: Folder) -> None:
    program = started(folder)
    card, start = running(build, folder, program)
    build.stop()
    time.sleep(3)
    failed = len(program.events("request.failed")) + len(program.events("stream.lost"))
    build.start()
    quiet(2)
    assert folder.standin.signals(start["pid"]) == []
    assert build.runs("build", card)[0]["state"] == "running"
    assert program.proc.poll() is None
    assert failed < 20, "no busy loop while the server is away"


def test_the_server_is_away_when_the_command_fails(
    build: FakeKaban, folder: Folder
) -> None:
    go = folder.path / "go"
    program = started(folder, plan=f"wait-file:{go};exit:3")
    card, _start = running(build, folder, program)
    build.stop()
    go.write_text("")
    time.sleep(3)
    build.start()
    restarted = time.monotonic()
    wait_for(lambda: build.card_lane("build", card) == "broken", timeout=1 + 3)
    assert time.monotonic() - restarted < 1 + 3
    run = build.runs("build", card)[0]
    assert run["state"] == "failed" and "exit status 3" in run["note"]


def test_a_slow_answer(build: FakeKaban, folder: Folder) -> None:
    slow = [False]

    def hook(request: Request) -> HoldAnswer | None:
        if slow[0] and request.path == "/api/v1/boards/build/cards":
            return HoldAnswer(3)
        return None

    build.hook = hook
    program = started(folder, timing={"request_timeout": 1})
    slow[0] = True
    line = program.wait_line(
        "request.failed", path="/api/v1/boards/build/cards", timeout=5
    )
    assert line["status"] is None
    program.wait_line("sweep.failed")
    assert program.proc.poll() is None


def test_a_server_error_is_lived_through(build: FakeKaban, folder: Folder) -> None:
    once: list[Request] = []

    def hook(request: Request) -> Respond | None:
        if request.path == "/api/v1/boards/build/workflow" and not once:
            once.append(request)
            return Respond(503, {"error": "busy"})
        return None

    program = started(folder)
    build.hook = hook
    program.wait_line("request.failed", status=503, timeout=4)
    sweeps = len(program.events("sweep.finished"))
    wait_for(lambda: len(program.events("sweep.finished")) > sweeps, timeout=4)
    assert program.proc.poll() is None
