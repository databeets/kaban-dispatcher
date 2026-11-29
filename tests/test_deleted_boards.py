"""Deleted boards are dropped; boards named but missing are waited for."""

import time
from pathlib import Path

from tests.conftest import Folder, wait_for
from tests.fake_kaban import Delay, FakeKaban, Request
from tests.test_dispatch import claimed, quiet, started


def lines_after(lines: list[dict[str, object]], event: str) -> list[dict[str, object]]:
    index = next(i for i, line in enumerate(lines) if line["event"] == event)
    return lines[index + 1 :]


def test_the_owner_deletes_a_served_board(build: FakeKaban, folder: Folder) -> None:
    build.create_card("build")
    program = started(folder, boards=["build"])
    build.delete_board("build")
    deleted_at = time.monotonic()
    program.wait_line("board.dropped", board="build", timeout=2)
    assert time.monotonic() - deleted_at < 2
    after = len(build.requests)
    quiet(3)
    assert len(program.events("board.dropped")) == 1
    later = lines_after(program.lines(), "board.dropped")
    assert not [
        line
        for line in later
        if line["event"] in ("board.skipped", "request.failed", "stream.lost")
    ]
    assert not [
        r for r in build.requests[after:] if r.path.startswith("/api/v1/boards/build/")
    ]
    assert len(build.seen("GET", "/api/v1/events/stream")) == 1
    assert program.proc.poll() is None


def test_a_command_still_ending_when_its_board_goes(
    build: FakeKaban, folder: Folder
) -> None:
    program = started(folder, plan="report:done;sleep", timing={"exit_grace": 3})
    card = build.card_in("build", "work")
    wait_for(lambda: [r for r in build.runs("build", card) if r["state"] == "done"])
    reported = time.time()
    build.delete_board("build")
    start = wait_for(lambda: folder.standin.start_of(card))
    signals = wait_for(lambda: folder.standin.signals(start["pid"]), timeout=6)
    assert signals[0][0] == "SIGTERM"
    assert 3 - 0.3 <= signals[0][1] - reported <= 5
    program.wait_line("move.skipped", card=card, reason="board-deleted")
    assert not [r for r in build.requests if r.path.endswith(f"{card}/move")]
    assert Path(start["env"]["KABAN_RUN_DIR"]).is_dir()
    assert program.proc.poll() is None


def hold(build: FakeKaban, ending: str) -> None:
    def hook(request: Request) -> Delay | None:
        if request.method == "POST" and request.path.endswith(ending):
            return Delay(2)
        return None

    build.hook = hook


def test_the_board_goes_before_the_claim_arrives(
    build: FakeKaban, folder: Folder
) -> None:
    hold(build, "/runs")
    program = started(folder)
    card = build.card_in("build", "work")
    wait_for(lambda: build.claims("build", card))
    build.delete_board("build")
    line = program.wait_line("claim.refused", card=card, timeout=4)
    assert line["status"] == 404
    quiet(1.5)
    assert len(program.events("claim.refused", card=card)) == 1
    assert len(build.seen("POST", f"/api/v1/boards/build/cards/{card}/runs")) == 1
    assert folder.standin.starts() == []
    assert program.proc.poll() is None


def test_the_board_goes_before_the_move_arrives(
    build: FakeKaban, folder: Folder
) -> None:
    hold(build, "/move")
    program = started(folder, plan="report:done;exit:0")
    card = build.card_in("build", "work")
    path = f"/api/v1/boards/build/cards/{card}/move"
    wait_for(lambda: build.seen("POST", path))
    build.delete_board("build")
    line = program.wait_line("move.refused", card=card, timeout=4)
    assert line["status"] == 404
    quiet(1)
    assert len(program.events("move.refused", card=card)) == 1
    assert len(build.seen("POST", path)) == 1
    assert program.proc.poll() is None


def test_named_but_not_there_yet(build: FakeKaban, folder: Folder) -> None:
    program = started(folder, boards=["build", "later"])
    quiet(3)
    lines = program.events("board.skipped", board="later")
    assert [line["reason"] for line in lines] == ["board-missing"]
    build.create_board("later")
    card = build.card_in("later", "work")
    runs = wait_for(lambda: build.runs("later", card), timeout=3)
    assert runs[0]["claimed_by"] == "dispatcher"


def test_the_key_used_again(build: FakeKaban, folder: Folder) -> None:
    program = started(folder, boards=["build"])
    build.delete_board("build")
    program.wait_line("board.dropped")
    quiet(1.5)
    build.create_board("build")
    card = build.card_in("build", "work")
    claimed(build, card)
    wait_for(lambda: folder.standin.start_of(card))
    assert program.events("board.skipped") == []
