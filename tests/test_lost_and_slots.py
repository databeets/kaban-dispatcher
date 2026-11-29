"""Its own runs that it does not hold, and the limits on runs in progress."""

import time

from tests.conftest import Folder, wait_for
from tests.fake_kaban import FakeKaban, HoldAnswer, Request
from tests.test_dispatch import claimed, quiet, started


def test_restart_clears_its_own_open_run(build: FakeKaban, folder: Folder) -> None:
    mine = build.card_in("build", "work")
    build.claim("build", mine, actor="dispatcher", reporter="agent:stand-in")
    theirs = build.card_in("build", "work")
    build.claim("build", theirs, actor="dispatcher-2")
    program = started(folder)
    wait_for(lambda: build.card_lane("build", mine) == "broken")
    (run,) = build.runs("build", mine)
    assert (run["state"], run["ended_by"]) == ("failed", "dispatcher")
    assert run["note"].startswith("kaban-dispatcher: ")
    assert "restarted" in run["note"]
    quiet(1.5)
    (other,) = build.runs("build", theirs)
    assert other["state"] == "claimed" and build.card_lane("build", theirs) == "work"
    assert folder.standin.starts() == []
    line = program.wait_line("run.reported", card=mine)
    assert line["reason"] == "restarted"


def test_a_board_it_does_not_serve_is_cleared_too(
    build: FakeKaban, folder: Folder
) -> None:
    build.create_board("spare")
    card = build.card_in("spare", "work")
    build.claim("spare", card, actor="dispatcher")
    started(folder, boards=["build"])
    wait_for(lambda: build.runs("spare", card)[0]["state"] == "failed")
    assert build.runs("spare", card)[0]["ended_by"] == "dispatcher"


def test_a_run_found_later_is_lost_track_of(build: FakeKaban, folder: Folder) -> None:
    started(folder)
    card = build.card_in("build", "review")
    build.move("build", card, "other")  # a lane it does not serve
    build.claim("build", card, actor="dispatcher")
    wait_for(lambda: build.runs("build", card)[0]["state"] == "failed")
    assert "lost track" in build.runs("build", card)[0]["note"]


def test_a_claim_in_flight_is_not_lost(build: FakeKaban, folder: Folder) -> None:
    held: list[Request] = []

    def hook(request: Request) -> HoldAnswer | None:
        if request.method == "POST" and request.path.endswith("/runs") and not held:
            held.append(request)
            return HoldAnswer(2.5)
        return None

    build.hook = hook
    program = started(folder, timing={"request_timeout": 5})
    card = build.card_in("build", "work")
    wait_for(lambda: build.runs("build", card))
    time.sleep(2.5)
    wait_for(lambda: build.runs("build", card)[0]["state"] == "running")
    wait_for(lambda: len(folder.standin.starts()) == 1)
    assert len(program.events("sweep.started")) >= 3
    assert program.events("run.reported") == []
    assert len(build.claims("build", card)) == 1


def test_one_run_of_a_profile_at_a_time(build: FakeKaban, folder: Folder) -> None:
    program = started(folder)
    first = build.card_in("build", "work")
    claimed(build, first)
    second = build.card_in("build", "work")
    program.wait_line("card.skipped", card=second, reason="no-slot")
    quiet(1)
    assert build.runs("build", second) == []
    build.report("build", first, "r1", "failed", actor="owner")
    began = time.monotonic()
    claimed(build, second, timeout=1 + 1 + 3)
    assert time.monotonic() - began < 1 + 1 + 3
    assert program.events("sweep.started", trigger="slot-free")


def test_the_limit_in_all(build: FakeKaban, folder: Folder) -> None:
    profile = {
        "command": [str(folder.standin.path), "{card}", "{run}"],
        "reporter": "agent:elsewhere",
        "max_parallel": 2,
        "env": {"STANDIN_DIR": str(folder.standin.record), "STANDIN_PLAN": "sleep"},
    }
    started(
        folder, max_runs=1, profile={"max_parallel": 2}, profiles={"elsewhere": profile}
    )
    one = build.card_in("build", "work")
    two = build.card_in("build", "other")
    quiet(3)
    with_runs = [card for card in (one, two) if build.runs("build", card)]
    assert len(with_runs) == 1
    assert len(folder.standin.starts()) == 1
