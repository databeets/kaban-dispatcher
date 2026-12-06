"""The move for each outcome, and the refusals on the way."""

import threading
import time

import pytest

from tests.conftest import Folder, wait_for
from tests.fake_kaban import Delay, FakeKaban, Request, workflow_w
from tests.test_dispatch import quiet, started
from tests.test_held_run import ended


def moves(kaban: FakeKaban, card: str) -> list[Request]:
    """Move requests over HTTP: the dispatcher's (the owner's go around HTTP)."""
    return kaban.seen("POST", f"/api/v1/boards/build/cards/{card}/move")


def test_needs_input_goes_to_asked(build: FakeKaban, folder: Folder) -> None:
    started(folder, plan="report:needs-input;exit:0")
    card = build.card_in("build", "work")
    wait_for(lambda: build.card_lane("build", card) == "asked")


def test_failed_by_the_agent_goes_to_broken(build: FakeKaban, folder: Folder) -> None:
    started(folder, plan="report:failed;exit:0")
    card = build.card_in("build", "work")
    wait_for(lambda: build.card_lane("build", card) == "broken")
    assert build.runs("build", card)[0]["ended_by"] == "agent:stand-in"


def test_outcomes_changed_during_the_run(build: FakeKaban, folder: Folder) -> None:
    go = folder.path / "go"
    started(folder, plan=f"wait-file:{go};report:done;exit:0")
    card = build.card_in("build", "work")
    wait_for(lambda: folder.standin.start_of(card))
    outcomes = {"work": {"done": "asked", "needs-input": "asked", "failed": "broken"}}
    build.replace_workflow("build", workflow_w(outcomes=outcomes))
    go.write_text("")
    wait_for(lambda: build.card_lane("build", card) == "asked")


def test_the_agent_edits_the_card_after_reporting(
    build: FakeKaban, folder: Folder
) -> None:
    started(folder, plan="report:done;title:New title;exit:0")
    card = build.card_in("build", "work")
    wait_for(lambda: build.card_lane("build", card) == "review")
    (move,) = moves(build, card)
    assert move.body == {"lane": "review", "actor": "dispatcher", "lane_revision": 2}
    assert build.boards["build"].cards[card]["title"] == "New title"


def test_moved_by_the_owner_after_the_report(build: FakeKaban, folder: Folder) -> None:
    go = folder.path / "go"
    program = started(folder, plan=f"report:done;wait-file:{go};exit:0")
    card = build.card_in("build", "work")
    ended(build, card)
    build.move("build", card, "todo")
    go.write_text("")
    line = program.wait_line("move.skipped", card=card, timeout=4)
    assert (line["outcome"], line["reason"]) == ("done", "card-elsewhere")
    quiet(1)
    assert build.card_lane("build", card) == "todo"
    assert len(moves(build, card)) == 1


def test_the_actor_lost_its_kind_during_the_run(
    build: FakeKaban, folder: Folder
) -> None:
    go = folder.path / "go"
    program = started(folder, plan=f"wait-file:{go};report:done;exit:0")
    card = build.card_in("build", "work")
    wait_for(lambda: folder.standin.start_of(card))
    build.replace_workflow(
        "build", workflow_w(actors={"owner": ["owner"], "dispatcher": ["dispatcher-2"]})
    )
    go.write_text("")
    line = program.wait_line("move.refused", card=card, timeout=5)
    assert (line["status"], line["to"], line["outcome"]) == (403, "review", "done")
    quiet(2.5)
    assert build.card_lane("build", card) == "work"
    assert len(program.events("move.refused")) == 1
    assert program.proc.poll() is None


def test_no_move_named(kaban: FakeKaban, folder: Folder) -> None:
    outcomes = {"work": {"done": "review", "needs-input": "asked"}}
    kaban.create_board("build", workflow_w(outcomes=outcomes))
    program = started(folder, plan="report:failed;exit:0")
    card = kaban.card_in("build", "work")
    line = program.wait_line("move.skipped", card=card, timeout=5)
    assert (line["outcome"], line["reason"]) == ("failed", "no-target")
    quiet(2)
    state = kaban.boards["build"].cards[card]
    assert (state["lane"], state["revision"]) == ("work", 2)
    assert len(program.events("move.skipped", card=card)) == 1


def test_done_reported_while_no_dispatcher_ran(
    build: FakeKaban, folder: Folder
) -> None:
    card = build.card_in("build", "work")
    build.claim("build", card, actor="dispatcher", reporter="agent:stand-in")
    build.report("build", card, "r1", "done", actor="agent:stand-in")
    started(folder)
    wait_for(lambda: build.card_lane("build", card) == "review")
    quiet(2)
    (move,) = moves(build, card)
    assert move.body["actor"] == "dispatcher"
    assert folder.standin.starts() == []


def test_owner_and_dispatcher_end_the_same_run(
    build: FakeKaban, folder: Folder
) -> None:
    received = threading.Event()

    def hook(request: Request) -> Delay | None:
        body = request.body if isinstance(request.body, dict) else {}
        if request.path.endswith("/report") and body.get("state") == "failed":
            received.set()  # the relay has the dispatcher's report and holds it
            return Delay(2)
        return None

    build.hook = hook
    program = started(folder, plan="exit:3", timing={"request_timeout": 5})
    card = build.card_in("build", "work")
    start = wait_for(lambda: folder.standin.start_of(card))
    assert received.wait(timeout=10)
    exit_at = time.monotonic()
    build.report("build", card, "r1", "failed", actor="owner", note="Stop.")
    assert start is not None
    line = program.wait_line("report.refused", card=card, timeout=5)
    assert (line["status"], line["reason"]) == (409, "run-ended")
    wait_for(lambda: build.card_lane("build", card) == "broken", timeout=5)
    assert time.monotonic() - exit_at < 5
    run = build.runs("build", card)[0]
    assert (run["note"], run["ended_by"]) == ("Stop.", "owner")


@pytest.mark.parametrize("outcome", ["needs-input", "failed"])
def test_null_outcome_leaves_card_in_place(
    kaban: FakeKaban, folder: Folder, outcome: str
) -> None:
    outcomes = {"work": {"done": "review", "needs-input": None, "failed": None}}
    kaban.create_board("build", workflow_w(outcomes=outcomes))
    program = started(folder, plan=f"report:{outcome};exit:0")
    card = kaban.card_in("build", "work")
    line = program.wait_line("move.skipped", card=card, timeout=5)
    assert (line["outcome"], line["reason"]) == (outcome, "no-target")
    quiet(1.5)
    state = kaban.boards["build"].cards[card]
    assert (state["lane"], state["revision"], state["lane_revision"]) == ("work", 2, 2)
    assert len(program.events("move.skipped", card=card)) == 1
