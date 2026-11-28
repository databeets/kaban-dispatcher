"""The whole flow, as the program runs it, against the stand-in server."""

import json
import os
import signal
from pathlib import Path

from tests.conftest import Folder, group_alive, wait_for
from tests.fake_kaban import FakeKaban
from tests.test_dispatch import started


def open_runs(kaban: FakeKaban) -> list[dict[str, object]]:
    found = []
    for board in kaban.boards:
        for card in kaban.boards[board].cards:
            found += [
                r
                for r in kaban.runs(board, card)
                if r["state"] in ("claimed", "running")
            ]
    return found


def wait_until_in(kaban: FakeKaban, card: str, lane: str) -> None:
    wait_for(lambda: kaban.card_lane("build", card) == lane, timeout=8)


def plan_for(folder: Folder, card: str, plan: str) -> None:
    """Each card's own plan, read by the stand-in through its record folder."""
    (folder.path / f"plan-{card}").write_text(plan)


def test_the_whole_flow(build: FakeKaban, folder: Folder) -> None:
    script = folder.path / "by-card"
    script.write_text(
        f'#!/bin/sh\nexport STANDIN_PLAN="$(cat {folder.path}/plan-$KABAN_CARD)"\n'
        f'exec {folder.standin.path} "$@"\n'
    )
    script.chmod(0o755)
    waiting = build.create_card("build")["id"]
    plan_for(folder, waiting, "report:done;exit:0")
    build.move("build", waiting, "work")  # moved before the dispatcher started
    program = started(
        folder,
        profile={
            "command": [str(script), "{card}", "{run}"],
            "max_parallel": 4,
            "timeout": 2,
        },
    )
    wait_for(lambda: build.card_lane("build", waiting) == "review")
    outcomes = {"report:done;exit:0": "review", "report:needs-input;exit:0": "asked"}
    outcomes |= {
        "report:failed;exit:0": "broken",
        "sleep": "broken",
        "exit:4": "broken",
    }
    cards = {}
    for plan, lane in outcomes.items():
        card = build.create_card("build")["id"]
        plan_for(folder, card, plan)
        build.move("build", card, "work")
        cards[card] = lane
    for card, lane in cards.items():
        wait_until_in(build, card, lane)
        assert len(build.runs("build", card)) == 1
        start = folder.standin.start_of(card)
        assert start is not None
        assert start["argv"][1:] == [card, "r1"]
        assert start["env"]["KABAN_CARD"] == card
        assert Path(start["env"]["KABAN_RUN_DIR"], "run.json").exists()
    hanging = next(
        card for card in cards if (folder.path / f"plan-{card}").read_text() == "sleep"
    )
    assert "time limit" in build.runs("build", hanging)[0]["note"]
    assert len(folder.standin.starts()) == 1 + len(cards)
    program.signal()
    assert program.wait() == 0
    assert open_runs(build) == []


def test_stop_and_restart_leave_nothing_open(build: FakeKaban, folder: Folder) -> None:
    program = started(folder, plan="sleep", profile={"max_parallel": 2})
    first = build.card_in("build", "work")
    second = build.card_in("build", "work")
    wait_for(lambda: len(folder.standin.starts()) == 2)
    program.signal()
    assert program.wait() == 0
    assert open_runs(build) == []
    for start in folder.standin.starts():
        assert not group_alive(start["pgid"])
    assert {build.card_lane("build", c) for c in (first, second)} == {"broken"}
    third = build.card_in("build", "work")
    again = folder.run(name="again")
    wait_for(lambda: len(folder.standin.starts()) == 3)
    again.signal(signal.SIGKILL)
    again.wait()
    leftover = folder.standin.start_of(third)
    assert leftover is not None
    os.killpg(leftover["pgid"], signal.SIGKILL)
    last = folder.run(name="last")
    wait_for(lambda: open_runs(build) == [], timeout=5)
    assert "restarted" in build.runs("build", third)[0]["note"]
    last.signal()
    assert last.wait() == 0
    assert open_runs(build) == []
    lines = [json.loads(line) for line in last.err_path.read_text().splitlines()]
    assert lines[-1]["exit_status"] == 0
