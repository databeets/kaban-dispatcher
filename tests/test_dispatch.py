"""Which cards are claimed, and when: the program against the stand-in server."""

import time
from typing import Any

from tests.conftest import Folder, Program, wait_for
from tests.fake_kaban import (
    DropAnswer,
    FakeKaban,
    Request,
    Respond,
    workflow_w,
)


def started(folder: Folder, **config: Any) -> Program:
    folder.config(**config)
    program = folder.run()
    program.wait_line("sweep.finished")
    return program


def claimed(kaban: FakeKaban, card: str, timeout: float = 3) -> dict[str, object]:
    runs = wait_for(lambda: kaban.runs("build", card), timeout=timeout)
    return runs[0]


def quiet(seconds: float) -> None:
    time.sleep(seconds)


def test_a_card_moved_into_the_lane_is_claimed(
    build: FakeKaban, folder: Folder
) -> None:
    program = started(folder)
    card = build.card_in("build", "work")
    moved_at = time.monotonic()
    run = claimed(build, card)
    assert time.monotonic() - moved_at < 3
    assert {k: run[k] for k in ("lane", "lane_revision", "runner", "skill")} == {
        "lane": "work",
        "lane_revision": 2,
        "runner": "stand-in",
        "skill": "do-work",
    }
    assert (run["claimed_by"], run["reporter"]) == ("dispatcher", "agent:stand-in")
    wait_for(lambda: folder.standin.start_of(card))
    quiet(1)
    assert len(folder.standin.starts()) == 1
    line = program.wait_line("run.claimed", card=card)
    assert (line["run"], line["adopted"], line["lane_revision"]) == ("r1", False, 2)


def test_lanes_and_boards_that_are_not_served(build: FakeKaban, folder: Folder) -> None:
    build.create_board("spare")
    program = started(folder, boards=["build"])
    in_todo = build.create_card("build")["id"]
    in_other = build.card_in("build", "other")
    on_spare = build.card_in("spare", "work")
    quiet(2.5)
    for board, card in (("build", in_todo), ("build", in_other), ("spare", on_spare)):
        assert build.runs(board, card) == []
    assert folder.standin.starts() == []
    sweeps = program.events("sweep.started", trigger="interval")
    assert sweeps, "interval sweeps ran"


def test_runner_names_are_compared_exactly(build: FakeKaban, folder: Folder) -> None:
    folder.config()
    path = folder.path / "dispatcher.toml"
    path.write_text(
        path.read_text().replace('[profiles."stand-in"]', '[profiles."Stand-in"]')
    )
    program = folder.run()
    program.wait_line("sweep.finished")
    card = build.card_in("build", "work")
    quiet(2)
    assert build.runs("build", card) == []


def test_cards_waiting_at_start_up_oldest_first(
    build: FakeKaban, folder: Folder
) -> None:
    cards = [build.create_card("build")["id"] for _ in range(3)]
    for card in (cards[2], cards[0], cards[1]):
        build.move("build", card, "work")
    program = started(folder)
    claimed(build, cards[0])
    line = program.wait_line("sweep.finished")
    assert line["claimed"] == 1
    assert program.events("sweep.started")[0]["trigger"] == "start"
    quiet(1.5)
    assert build.runs("build", cards[1]) == [] and build.runs("build", cards[2]) == []
    assert program.events("card.skipped", card=cards[1], reason="no-slot")


def test_the_interval_sweep_finds_a_skill_created_later(
    build: FakeKaban, folder: Folder
) -> None:
    (folder.path / "skills" / "do-work.md").unlink()
    program = started(folder)
    card = build.card_in("build", "work")
    program.wait_line("card.skipped", card=card, reason="skill-missing")
    (folder.path / "skills" / "do-work.md").write_text("Do the work.\n")
    claimed(build, card, timeout=1 + 3)
    assert len(program.events("card.skipped", card=card, reason="skill-missing")) == 1


def test_dispatch_uses_skills_dirs_override_and_nested_skill_md(
    build: FakeKaban, folder: Folder
) -> None:
    work_skills = folder.path / "work-skills"
    base_skills = folder.path / "base-skills"
    (work_skills / "do-work").mkdir(parents=True)
    (base_skills / "do-work").mkdir(parents=True)
    (work_skills / "do-work" / "SKILL.md").write_text("Work override skill.\n")
    (base_skills / "do-work" / "SKILL.md").write_text("Base generic skill.\n")

    program = started(
        folder,
        plan="report:done;exit:0",
        skills_dirs=[str(work_skills), str(base_skills)],
    )
    card = build.card_in("build", "work")
    wait_for(lambda: folder.standin.start_of(card), timeout=5)
    start = folder.standin.start_of(card)
    assert start is not None
    assert start["files"]["skill.md"] == "Work override skill.\n"
    wait_for(lambda: build.card_lane("build", card) == "review", timeout=5)
    program.signal()
    assert program.wait() == 0


def test_a_replaced_workflow_is_swept_at_once(build: FakeKaban, folder: Folder) -> None:
    program = started(folder, timing={"sweep_interval": 600})
    card = build.card_in("build", "other")
    quiet(0.5)
    build.replace_workflow("build", workflow_w(lane_other={"runner": "stand-in"}))
    run = claimed(build, card)
    assert run["lane"] == "other"
    assert program.events("sweep.started", trigger="workflow-replaced")


def test_blocked_then_claimed_when_the_dependency_is_done(
    build: FakeKaban, folder: Folder
) -> None:
    program = started(folder, timing={"sweep_interval": 600})
    blocker = build.create_card("build")["id"]
    card = build.create_card("build", depends_on=[blocker])["id"]
    build.move("build", card, "work")
    program.wait_line("card.skipped", card=card, reason="blocked")
    assert build.runs("build", card) == []
    build.move("build", blocker, "done")
    claimed(build, card)
    assert program.events("sweep.started", trigger="done-lane")


def test_unblocked_by_an_edit(build: FakeKaban, folder: Folder) -> None:
    program = started(folder, timing={"sweep_interval": 600})
    blocker = build.create_card("build")["id"]
    card = build.create_card("build", depends_on=[blocker])["id"]
    build.move("build", card, "work")
    program.wait_line("card.skipped", card=card, reason="blocked")
    build.edit("build", card, depends_on=[])
    claimed(build, card)


def test_a_refused_claim_is_sent_once(build: FakeKaban, folder: Folder) -> None:
    def hook(request: Request) -> Respond | None:
        if request.method == "POST" and request.path.endswith("/runs"):
            return Respond(
                409, {"error": "not in an agent lane", "reason": "not-agent-lane"}
            )
        return None

    build.hook = hook
    program = started(folder)
    card = build.card_in("build", "work")
    quiet(3)
    assert len(build.claims("build", card)) == 1
    assert build.runs("build", card) == []
    (line,) = program.events("claim.refused", card=card)
    assert (line["status"], line["reason"], line["level"]) == (
        409,
        "not-agent-lane",
        "info",
    )
    assert program.proc.poll() is None


def test_blocked_refusal_may_be_tried_at_later_sweeps(
    build: FakeKaban, folder: Folder
) -> None:
    def hook(request: Request) -> Respond | None:
        if request.method == "GET" and request.path == "/api/v1/boards/build/cards":
            status, listing = build.route(request)
            for item in listing["cards"]:
                item["depends_on"] = []
            return Respond(status, listing)
        return None

    build.hook = hook
    program = started(folder)
    blocker = build.create_card("build")["id"]
    card = build.create_card("build", depends_on=[blocker])["id"]
    build.move("build", card, "work")
    quiet(3.5)
    assert build.runs("build", card) == []
    claims = len(build.claims("build", card))
    sweeps = len(program.events("sweep.started"))
    assert 2 <= claims <= sweeps + 1
    (line,) = program.events("claim.refused", card=card)
    assert (line["status"], line["reason"]) == (409, "blocked")
    assert folder.standin.starts() == []


def test_a_sweep_reads_no_card_by_card(build: FakeKaban, folder: Folder) -> None:
    for _ in range(3):
        build.card_in("build", "review")
    program = started(folder)
    first = len(build.requests)
    wait_for(lambda: len(program.events("sweep.finished")) >= 3)
    paths = {
        r.path for r in build.requests[first:] if r.path != "/api/v1/events/stream"
    }
    assert paths <= {
        "/api/v1/boards",
        "/api/v1/boards/build/workflow",
        "/api/v1/boards/build/cards",
    }


def test_not_a_dispatcher_of_the_board(build: FakeKaban, folder: Folder) -> None:
    program = started(folder, actor="dispatcher-3")
    card = build.card_in("build", "work")
    quiet(2.5)
    assert build.runs("build", card) == []
    lines = program.events("board.skipped", board="build", reason="not-dispatcher")
    assert len(lines) == 1


def test_open_run_of_another_claimer(build: FakeKaban, folder: Folder) -> None:
    card = build.card_in("build", "work")
    build.claim("build", card, actor="dispatcher-2")
    program = started(folder)
    quiet(2)
    (run,) = build.runs("build", card)
    assert (run["state"], run["claimed_by"]) == ("claimed", "dispatcher-2")
    assert len(program.events("card.skipped", card=card, reason="has-run")) == 1


def test_a_failed_run_is_not_retried(build: FakeKaban, folder: Folder) -> None:
    card = build.card_in("build", "work")
    build.claim("build", card, actor="dispatcher-2")
    build.report("build", card, "r1", "failed", actor="dispatcher-2")
    program = started(folder)
    quiet(3)
    assert len(build.runs("build", card)) == 1
    assert folder.standin.starts() == []
    lines = program.events("card.skipped", card=card)
    assert [(line["lane_revision"], line["reason"]) for line in lines] == [
        (2, "has-run")
    ]


def test_a_command_that_failed_is_not_started_again(
    kaban: FakeKaban, folder: Folder
) -> None:
    kaban.create_board("build", workflow_w(outcomes={}))
    started(folder, plan="exit:3")
    card = kaban.card_in("build", "work")
    wait_for(lambda: [r for r in kaban.runs("build", card) if r["state"] == "failed"])
    quiet(2.5)
    assert len(kaban.runs("build", card)) == 1
    assert len(folder.standin.starts()) == 1


def test_a_new_visit_is_a_new_attempt(build: FakeKaban, folder: Folder) -> None:
    started(folder, plan="report:failed;exit:0")
    card = build.card_in("build", "work")
    wait_for(lambda: build.card_lane("build", card) == "broken")
    build.move("build", card, "work")
    wait_for(lambda: len(build.runs("build", card)) == 2)
    runs = build.runs("build", card)
    assert runs[1]["id"] == "r2" and runs[1]["lane_revision"] == 4
    wait_for(lambda: len(folder.standin.starts()) == 2)


def test_a_board_created_while_running_is_served(
    kaban: FakeKaban, folder: Folder
) -> None:
    started(folder)
    kaban.create_board("later")
    card = kaban.card_in("later", "work")
    runs = wait_for(lambda: kaban.runs("later", card), timeout=3)
    assert runs[0]["claimed_by"] == "dispatcher"


def test_two_dispatchers_start_a_card_once(build: FakeKaban, folder: Folder) -> None:
    folder.config(plan="report:done;exit:0")
    first = folder.run(name="first")
    folder.config(
        plan="report:done;exit:0",
        actor="dispatcher-2",
        name="second.toml",
        state_dir="state-2",
    )
    second = folder.run(config="second.toml", name="second")
    first.wait_line("sweep.finished")
    second.wait_line("sweep.finished")
    card = build.card_in("build", "work")
    wait_for(lambda: build.card_lane("build", card) == "review")
    quiet(1.5)
    assert len(build.runs("build", card)) == 1
    assert len(folder.standin.starts()) == 1
    claims = [p for p in (first, second) if p.events("run.claimed", card=card)]
    assert len(claims) == 1
    other = second if claims[0] is first else first
    refused = other.events("claim.refused", card=card, status=409, reason="run-exists")
    skipped = other.events("card.skipped", card=card, reason="has-run")
    assert refused or skipped


def test_one_dispatcher_per_state_folder(build: FakeKaban, folder: Folder) -> None:
    first = started(folder)
    second = folder.run(name="second")
    assert second.wait(timeout=5) == 3
    (line,) = second.lines()
    assert (line["event"], line["key"]) == ("config.invalid", "state_dir")
    assert "another dispatcher" in line["message"]
    check = folder.run("--check", name="check")
    assert check.wait(timeout=5) == 0
    assert first.proc.poll() is None
    first.signal()
    assert first.wait() == 0
    third = folder.run(name="third")
    third.wait_line("sweep.finished")
    assert third.proc.poll() is None


def test_adoption_after_a_lost_claim_answer(build: FakeKaban, folder: Folder) -> None:
    dropped: list[Request] = []

    def hook(request: Request) -> DropAnswer | None:
        if request.method == "POST" and request.path.endswith("/runs") and not dropped:
            dropped.append(request)
            return DropAnswer()
        return None

    build.hook = hook
    program = started(folder, plan="report:done;exit:0")
    card = build.card_in("build", "work")
    wait_for(lambda: build.card_lane("build", card) == "review", timeout=5)
    assert len(build.claims("build", card)) == 2
    (run,) = build.runs("build", card)
    assert run["state"] == "done"
    assert len(folder.standin.starts()) == 1
    assert program.wait_line("run.claimed", card=card)["adopted"] is True


def test_one_stream_without_a_query(build: FakeKaban, folder: Folder) -> None:
    build.create_board("spare")
    started(folder, boards=["build"])
    quiet(2)
    streams = build.seen("GET", "/api/v1/events/stream")
    assert len(streams) == 1 and streams[0].query == ""
    assert all(r.path.startswith("/api/v1/") for r in build.requests)


def test_a_sweep_after_each_reconnect(build: FakeKaban, folder: Folder) -> None:
    refuse = [False]

    def hook(request: Request) -> Respond | None:
        if request.path == "/api/v1/events/stream" and refuse[0]:
            return Respond(503, {"error": "not now"})
        return None

    build.hook = hook
    program = started(folder, timing={"sweep_interval": 600})
    refuse[0] = True
    build.close_streams()
    program.wait_line("stream.lost")
    card = build.card_in("build", "work")
    quiet(1)
    assert build.runs("build", card) == []
    refuse[0] = False
    claimed(build, card, timeout=3)
    assert program.events("sweep.started", trigger="reconnect")


def test_skills_by_type_dispatch_and_runner_isolation(
    kaban: FakeKaban, folder: Folder
) -> None:
    wf = workflow_w(
        lane_work={
            "skill": "amy-process",
            "runner": "amy-worker",
            "skills_by_type": {
                "slack-amy": "amy-slack-intake",
                "duty:*": {"skill": "amy-ritual"},
                "inbox:email": {
                    "skill": "amy-untrusted-triage",
                    "runner": "amy-untrusted",
                },
            },
        }
    )
    kaban.create_board("build", wf)
    (folder.path / "skills" / "amy-process.md").write_text("Process fallback.\n")
    (folder.path / "skills" / "amy-slack-intake.md").write_text("Slack intake.\n")
    (folder.path / "skills" / "amy-ritual.md").write_text("Ritual duty.\n")
    (folder.path / "skills" / "amy-untrusted-triage.md").write_text(
        "Untrusted triage.\n"
    )

    worker_profile = {
        "command": [str(folder.standin.path), "{card}", "{run}"],
        "reporter": "agent:amy-worker",
        "timeout": 20,
        "max_parallel": 4,
        "env": {
            "STANDIN_DIR": str(folder.standin.record),
            "STANDIN_PLAN": "report:done;exit:0",
        },
    }
    program = started(
        folder,
        timing={"sweep_interval": 600},
        profiles={"amy-worker": worker_profile},
    )

    c_slack = kaban.card_in("build", "work", type="slack-amy")
    c_duty = kaban.card_in("build", "work", type="duty:morning")
    c_email = kaban.card_in("build", "work", type="inbox:email")
    c_plain = kaban.card_in("build", "work")

    wait_for(
        lambda: all(
            kaban.card_lane("build", cid) == "review"
            for cid in (c_slack, c_duty, c_plain)
        ),
        timeout=5,
    )

    quiet(1.0)
    assert kaban.runs("build", c_email) == []
    assert kaban.card_lane("build", c_email) == "work"

    expected = {
        c_slack: ("amy-slack-intake", "Slack intake.\n"),
        c_duty: ("amy-ritual", "Ritual duty.\n"),
        c_plain: ("amy-process", "Process fallback.\n"),
    }
    for cid, (skill_name, skill_body) in expected.items():
        (run,) = kaban.runs("build", cid)
        assert (run["skill"], run["runner"]) == (skill_name, "amy-worker")
        start = folder.standin.start_of(cid)
        assert start is not None
        assert start["env"]["KABAN_SKILL"] == skill_name
        assert start["files"]["skill.md"] == skill_body

    # A second dispatcher serving `amy-untrusted` picks up `inbox:email`.
    untrusted_profile = {
        "command": [str(folder.standin.path), "{card}", "{run}"],
        "reporter": "agent:amy-untrusted",
        "timeout": 20,
        "env": {
            "STANDIN_DIR": str(folder.standin.record),
            "STANDIN_PLAN": "report:done;exit:0",
        },
    }
    folder.config(
        actor="dispatcher-2",
        state_dir="state-2",
        name="untrusted.toml",
        timing={"sweep_interval": 600},
        profiles={"amy-untrusted": untrusted_profile},
    )
    second = folder.run(config="untrusted.toml", name="untrusted")
    second.wait_line("sweep.finished")
    wait_for(lambda: kaban.card_lane("build", c_email) == "review", timeout=5)
    (email_run,) = kaban.runs("build", c_email)
    assert (email_run["skill"], email_run["runner"], email_run["claimed_by"]) == (
        "amy-untrusted-triage",
        "amy-untrusted",
        "dispatcher-2",
    )
    email_start = folder.standin.start_of(c_email)
    assert email_start is not None
    assert email_start["env"]["KABAN_SKILL"] == "amy-untrusted-triage"
    assert email_start["files"]["skill.md"] == "Untrusted triage.\n"
    program.signal()
    second.signal()
    assert program.wait() == 0
    assert second.wait() == 0


def test_card_updated_lane_revision_auto_resumes_needs_input(
    kaban: FakeKaban, folder: Folder
) -> None:
    outcomes = {"work": {"done": "review", "needs-input": None, "failed": None}}
    kaban.create_board("build", workflow_w(outcomes=outcomes))
    program = started(
        folder,
        timing={"sweep_interval": 600},
        plan="report:needs-input;exit:0",
    )
    card = kaban.card_in("build", "work")
    program.wait_line("move.skipped", card=card, outcome="needs-input", timeout=5)
    program.wait_line("card.skipped", card=card, reason="has-run", timeout=5)
    assert len(kaban.runs("build", card)) == 1
    assert kaban.card_lane("build", card) == "work"

    # Owner answers question -> Kaban bumps lane_revision & emits card.updated.
    kaban.edit("build", card, lane_revision=3)
    wait_for(lambda: len(kaban.runs("build", card)) == 2, timeout=5)
    runs = kaban.runs("build", card)
    assert (runs[1]["id"], runs[1]["lane_revision"]) == ("r2", 3)
    wait_for(lambda: len(folder.standin.starts()) == 2, timeout=5)
    assert program.events("sweep.started", trigger="interval") == []


def test_card_updated_type_rechecks_and_claims_card(
    kaban: FakeKaban, folder: Folder
) -> None:
    wf = workflow_w(
        lane_work={
            "skill": "amy-process",
            "runner": "elsewhere",
            "skills_by_type": {
                "slack-amy": {"skill": "amy-slack-intake", "runner": "stand-in"},
            },
        }
    )
    kaban.create_board("build", wf)
    (folder.path / "skills" / "amy-slack-intake.md").write_text("Slack intake.\n")
    program = started(
        folder,
        timing={"sweep_interval": 600},
        plan="report:done;exit:0",
    )
    card = kaban.card_in("build", "work")
    quiet(0.6)
    assert kaban.runs("build", card) == []

    # Changing type to one served by `stand-in` fires card.updated(fields=["type"]).
    kaban.edit("build", card, type="slack-amy")
    wait_for(lambda: kaban.card_lane("build", card) == "review", timeout=5)
    (run,) = kaban.runs("build", card)
    assert (run["skill"], run["runner"]) == ("amy-slack-intake", "stand-in")
    assert program.events("sweep.started", trigger="interval") == []
