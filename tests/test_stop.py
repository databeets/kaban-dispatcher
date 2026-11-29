"""Stopping on a signal, the deadline, a second signal, a refused token, a crash."""

import json
import os
import signal
import time
from pathlib import Path
from typing import Any

from tests.conftest import Folder, Program, group_alive, wait_for
from tests.fake_kaban import FakeKaban
from tests.test_dispatch import quiet, started
from tests.test_start import Tokens


def running(
    build: FakeKaban, folder: Folder, program: Program
) -> tuple[str, dict[str, Any]]:
    card = build.card_in("build", "work")
    wait_for(
        lambda: (
            build.runs("build", card)
            and build.runs("build", card)[0]["state"] == "running"
        )
    )
    start = wait_for(lambda: folder.standin.start_of(card))
    return card, start


def test_stop_with_nothing_running(build: FakeKaban, folder: Folder) -> None:
    program = started(folder)
    program.signal()
    began = time.monotonic()
    assert program.wait(timeout=5) == 0
    assert time.monotonic() - began < 2
    lines = program.lines()
    assert (lines[-1]["event"], lines[-1]["exit_status"]) == ("dispatcher.stopped", 0)
    (stopping,) = [line for line in lines if line["event"] == "dispatcher.stopping"]
    assert (stopping["reason"], stopping["signal"]) == ("signal", "SIGTERM")
    for line in lines:
        assert set(line) >= {"at", "level", "event", "board", "card", "run", "message"}


def test_stop_with_a_command_running(build: FakeKaban, folder: Folder) -> None:
    program = started(folder)
    card, start = running(build, folder, program)
    program.signal()
    signalled = time.time()
    began = time.monotonic()
    assert program.wait(timeout=12) == 0
    assert time.monotonic() - began < 10
    (term, *_) = folder.standin.signals(start["pid"])
    assert term[0] == "SIGTERM" and term[1] - signalled < 1
    assert not group_alive(start["pgid"])
    run = build.runs("build", card)[0]
    assert run["state"] == "failed" and "stopped" in run["note"]
    assert build.card_lane("build", card) == "broken"
    assert program.events("run.reported", card=card)[0]["reason"] == "stopped"


def test_interrupt_from_the_keyboard(build: FakeKaban, folder: Folder) -> None:
    program = started(folder)
    card, _start = running(build, folder, program)
    program.signal(signal.SIGINT)
    assert program.wait(timeout=12) == 0
    assert build.runs("build", card)[0]["state"] == "failed"


def test_nothing_new_is_claimed_while_stopping(
    build: FakeKaban, folder: Folder
) -> None:
    program = started(
        folder,
        plan="ignore-term;sleep",
        timing={"kill_grace": 4},
        profile={"max_parallel": 2},
    )
    _card, _start = running(build, folder, program)
    program.signal()
    time.sleep(1)
    second = build.card_in("build", "work")
    assert program.wait(timeout=12) == 0
    assert build.runs("build", second) == []
    assert len(folder.standin.starts()) == 1


def test_server_gone_at_the_stop(build: FakeKaban, folder: Folder) -> None:
    program = started(folder, timing={"stop_timeout": 3})
    card, start = running(build, folder, program)
    build.stop()
    program.signal()
    began = time.monotonic()
    assert program.wait(timeout=8) == 1
    assert time.monotonic() - began < 5
    assert not group_alive(start["pgid"])
    assert program.events("run.unreported", card=card)


def test_a_second_signal_kills_at_once(build: FakeKaban, folder: Folder) -> None:
    program = started(
        folder, plan="ignore-term;sleep", timing={"kill_grace": 20, "stop_timeout": 30}
    )
    card, start = running(build, folder, program)
    program.signal()
    time.sleep(1)
    program.signal()
    second = time.monotonic()
    wait_for(lambda: not group_alive(start["pgid"]), timeout=2)
    assert time.monotonic() - second < 1
    assert program.wait(timeout=10) == 0
    assert build.runs("build", card)[0]["state"] == "failed"


def test_the_token_is_removed_while_running(tmp_path: Path) -> None:
    tokens = Tokens()
    kaban = FakeKaban(
        tokens={tokens.dispatcher: "dispatcher", tokens.owner: "owner"}
    ).start()
    kaban.create_board("build")
    folder = Folder(tmp_path / "F", kaban)
    try:
        (folder.path / "d.token").write_text(tokens.dispatcher)
        program = started(
            folder,
            server={"url": kaban.url, "token_file": "d.token"},
            profile={"max_parallel": 2},
        )
        _card, start = running(kaban, folder, program)
        assert kaban.tokens is not None
        del kaban.tokens[tokens.dispatcher]
        second = kaban.card_in("build", "work")
        began = time.monotonic()
        assert program.wait(timeout=12) == 5
        assert time.monotonic() - began < 10
        assert not group_alive(start["pgid"])
        assert kaban.runs("build", second) == []
        assert program.events("token.refused")
        assert program.events("dispatcher.stopping", reason="token-refused")
    finally:
        folder.stop_all()
        kaban.stop()


def test_killed_and_started_again(build: FakeKaban, folder: Folder) -> None:
    program = started(folder)
    card, start = running(build, folder, program)
    program.signal(signal.SIGKILL)
    program.wait(timeout=5)
    os.killpg(start["pgid"], signal.SIGKILL)
    again = folder.run(name="again")
    wait_for(lambda: build.card_lane("build", card) == "broken", timeout=5)
    run = build.runs("build", card)[0]
    assert run["state"] == "failed" and "restarted" in run["note"]
    quiet(1)
    assert len(folder.standin.starts()) == 1
    assert again.proc.poll() is None


def test_lines_are_appended_to_the_log_file(build: FakeKaban, folder: Folder) -> None:
    (folder.path / "dispatcher.log").write_text('{"earlier": true}\n')
    program = started(folder, log_file="dispatcher.log")
    program.signal()
    assert program.wait() == 0
    lines = (folder.path / "dispatcher.log").read_text().splitlines()
    assert lines[0] == '{"earlier": true}'
    assert lines[1:] == program.err_path.read_text().splitlines()
    ats = [json.loads(line)["at"] for line in lines[1:]]
    assert ats == sorted(ats)
