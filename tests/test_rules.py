"""The candidate rules of design decision 5, on parsed JSON."""

from typing import Any

from kaban_dispatcher.model import Card, RunSummary, Workflow, parse_workflow
from kaban_dispatcher.rules import (
    CatchUp,
    Claim,
    Skip,
    Slots,
    View,
    plan_board,
    resolve_card_target,
    safe_skill_name,
    served_lane,
)
from tests.fake_kaban import full_workflow, workflow_w

PROFILES = ("stand-in",)


def workflow(**changes: Any) -> Workflow:
    return parse_workflow(full_workflow(workflow_w(**changes)))


def card(
    number: int,
    lane: str = "work",
    run: RunSummary | None = None,
    depends_on: tuple[str, ...] = (),
    lane_revision: int = 2,
    card_type: str | None = None,
) -> Card:
    return Card(
        id=f"task-{number:04d}",
        board="build",
        lane=lane,
        lane_revision=lane_revision,
        depends_on=depends_on,
        run=run,
        ai_budget_usd=None,
        type=card_type,
    )


def run(state: str, claimed_by: str = "dispatcher-2") -> RunSummary:
    return RunSummary("r1", state, "stand-in", claimed_by, "2026-11-28T10:00:00Z")


def view(**changes: Any) -> View:
    values: dict[str, Any] = {
        "actor": "dispatcher",
        "profiles": PROFILES,
        "held": set(),
        "claiming": set(),
        "attempted": set(),
        "caught_up": set(),
        "stopping": False,
    }
    values.update(changes)
    return View(**values)


def slots(max_runs: int = 4, max_parallel: int = 1) -> Slots:
    return Slots(max_runs, {"stand-in": max_parallel})


def skills(name: str | None) -> bytes | None:
    return {None: b"", "do-work": b"Do the work.\n"}.get(name)


def plan(cards: list[Card], wf: Workflow | None = None, **changes: Any) -> list[Any]:
    used = changes.pop("slots", None) or slots()
    lookup = changes.pop("skills", skills)
    return plan_board("build", wf or workflow(), cards, view(**changes), used, lookup)


def test_claims_a_card_in_a_served_lane() -> None:
    (action,) = plan([card(1)])
    assert isinstance(action, Claim)
    assert action.lane.slug == "work" and action.skill == b"Do the work.\n"


def test_unserved_lanes_are_left_alone() -> None:
    assert (
        plan([card(1, lane="todo"), card(2, lane="other"), card(3, lane="done")]) == []
    )


def test_runner_names_are_compared_exactly() -> None:
    used = Slots(4, {"Stand-in": 1})
    actions = plan_board(
        "build", workflow(), [card(1)], view(profiles=("Stand-in",)), used, skills
    )
    assert actions == []


def test_open_run_of_another_claimer() -> None:
    (action,) = plan([card(1, run=run("claimed"))])
    assert isinstance(action, Skip) and action.reason == "has-run"


def test_ended_run_is_not_retried() -> None:
    (action,) = plan([card(1, run=run("failed"))])
    assert isinstance(action, Skip) and action.reason == "has-run"


def test_its_own_ended_run_is_caught_up_once() -> None:
    own = card(1, run=run("done", claimed_by="dispatcher"))
    (action,) = plan([own])
    assert isinstance(action, CatchUp)
    (again,) = plan([own], caught_up={("build", own.id, "r1")})
    assert isinstance(again, Skip) and again.reason == "has-run"


def test_its_own_open_run_not_held_is_for_the_lost_run_rule() -> None:
    assert plan([card(1, run=run("running", claimed_by="dispatcher"))]) == []


def test_held_card_is_left_to_its_task() -> None:
    assert (
        plan([card(1, run=run("running", "dispatcher"))], held={("build", "task-0001")})
        == []
    )


def test_new_visit_has_no_run() -> None:
    (action,) = plan([card(1, lane_revision=4)], attempted={("build", "task-0001", 2)})
    assert isinstance(action, Claim)


def test_attempted_visit_is_not_claimed_again() -> None:
    assert plan([card(1)], attempted={("build", "task-0001", 2)}) == []
    assert plan([card(1)], claiming={("build", "task-0001")}) == []


def test_blocked_and_unblocked() -> None:
    blocker = card(1, lane="todo")
    waiting = card(2, depends_on=(blocker.id,))
    (action,) = plan([blocker, waiting])
    assert isinstance(action, Skip) and action.reason == "blocked"
    finished = card(1, lane="done")
    (claim,) = plan([finished, waiting])
    assert isinstance(claim, Claim)


def test_unknown_dependency_counts_as_blocked() -> None:
    (action,) = plan([card(2, depends_on=("task-0099",))])
    assert isinstance(action, Skip) and action.reason == "blocked"


def test_missing_skill() -> None:
    (action,) = plan([card(1)], skills=lambda name: None if name else b"")
    assert isinstance(action, Skip) and action.reason == "skill-missing"


def test_unsafe_skill_names() -> None:
    assert safe_skill_name("do-work") and safe_skill_name("a.b_c-1")
    for name in ("../dispatcher", ".hidden", "a..b", "a/b", "", "a b", "é"):
        assert not safe_skill_name(name), name


def test_lane_without_a_skill_is_claimed() -> None:
    (action,) = plan([card(1)], workflow(lane_work={"skill": None}))
    assert isinstance(action, Claim) and action.skill == b""


def test_no_slot() -> None:
    first, second = plan([card(1), card(2)])
    assert isinstance(first, Claim)
    assert isinstance(second, Skip) and second.reason == "no-slot"
    used = slots(max_runs=1, max_parallel=2)
    used.take("stand-in")
    (action,) = plan([card(3)], slots=used)
    assert isinstance(action, Skip) and action.reason == "no-slot"


def test_stopping_claims_nothing() -> None:
    assert plan([card(1)], stopping=True) == []


def test_oldest_first() -> None:
    actions = plan([card(7), card(3), card(5)], slots=slots(max_parallel=3))
    assert [a.card.id for a in actions] == ["task-0003", "task-0005", "task-0007"]


def test_only_one_card_with_the_rest_for_dependencies() -> None:
    blocker = card(1, lane="done")
    actions = plan_board(
        "build",
        workflow(),
        [blocker, card(2, depends_on=(blocker.id,)), card(3)],
        view(),
        slots(max_parallel=3),
        skills,
        only="task-0002",
    )
    assert [type(a).__name__ for a in actions] == ["Claim"]
    assert actions[0].card.id == "task-0002"


def _routed_workflow() -> Workflow:
    return workflow(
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


def _routed_skills(name: str | None) -> bytes | None:
    return {
        None: b"",
        "amy-process": b"Fallback process.\n",
        "amy-slack-intake": b"Slack intake.\n",
        "amy-ritual": b"Ritual duty.\n",
        "amy-untrusted-triage": b"Untrusted triage.\n",
    }.get(name)


def test_served_lane_and_resolve_card_target_with_skills_by_type() -> None:
    wf = _routed_workflow()
    # Lane-level checks (no card_type) match any possible runner.
    assert served_lane(wf, "work", ("amy-worker",)) is not None
    assert served_lane(wf, "work", ("amy-untrusted",)) is not None
    assert served_lane(wf, "work", ("other-runner",)) is None
    assert served_lane(wf, "review", ("amy-worker",)) is None

    # Card-level checks match only the card's resolved effective runner.
    assert served_lane(wf, "work", ("amy-worker",), card_type="inbox:email") is None
    assert (
        served_lane(wf, "work", ("amy-untrusted",), card_type="inbox:email") is not None
    )
    assert served_lane(wf, "work", ("amy-untrusted",), card_type=None) is None
    assert served_lane(wf, "work", ("amy-worker",), card_type=None) is not None

    work_lane = wf.lanes["work"]
    assert resolve_card_target(work_lane, "slack-amy", ("amy-worker",)) == (
        "amy-slack-intake",
        "amy-worker",
    )
    assert resolve_card_target(work_lane, "inbox:email", ("amy-worker",)) is None
    assert resolve_card_target(work_lane, "inbox:email", ("amy-untrusted",)) == (
        "amy-untrusted-triage",
        "amy-untrusted",
    )


def test_plan_board_skills_by_type_routing_and_runner_filtering() -> None:
    wf = _routed_workflow()
    cards = [
        card(1, card_type="slack-amy"),
        card(2, card_type="duty:morning"),
        card(3, card_type="inbox:email"),
        card(4, card_type=None),
    ]

    # Dispatcher serving only amy-worker skips inbox:email completely.
    worker_slots = Slots(10, {"amy-worker": 10})
    worker_actions = plan_board(
        "build",
        wf,
        cards,
        view(profiles=("amy-worker",)),
        worker_slots,
        _routed_skills,
    )
    assert [
        (a.card.id, a.skill_name, a.runner, a.skill)
        for a in worker_actions
        if isinstance(a, Claim)
    ] == [
        ("task-0001", "amy-slack-intake", "amy-worker", b"Slack intake.\n"),
        ("task-0002", "amy-ritual", "amy-worker", b"Ritual duty.\n"),
        ("task-0004", "amy-process", "amy-worker", b"Fallback process.\n"),
    ]
    assert [a.card.id for a in worker_actions] == [
        "task-0001",
        "task-0002",
        "task-0004",
    ]

    # Dispatcher serving only amy-untrusted claims only inbox:email.
    untrusted_slots = Slots(10, {"amy-untrusted": 10})
    untrusted_actions = plan_board(
        "build",
        wf,
        cards,
        view(profiles=("amy-untrusted",)),
        untrusted_slots,
        _routed_skills,
    )
    assert len(untrusted_actions) == 1
    claim = untrusted_actions[0]
    assert isinstance(claim, Claim)
    assert (claim.card.id, claim.skill_name, claim.runner, claim.skill) == (
        "task-0003",
        "amy-untrusted-triage",
        "amy-untrusted",
        b"Untrusted triage.\n",
    )


def test_plan_board_per_resolved_runner_slot_accounting_and_skip_details() -> None:
    wf = _routed_workflow()
    cards = [
        card(1, card_type="slack-amy"),
        card(2, card_type="duty:morning"),
        card(3, card_type="inbox:email"),
    ]
    mixed_slots = Slots(4, {"amy-worker": 1, "amy-untrusted": 1})
    actions = plan_board(
        "build",
        wf,
        cards,
        view(profiles=("amy-worker", "amy-untrusted")),
        mixed_slots,
        _routed_skills,
    )
    assert len(actions) == 3
    a1, a2, a3 = actions
    assert isinstance(a1, Claim) and (a1.card.id, a1.runner, a1.skill_name) == (
        "task-0001",
        "amy-worker",
        "amy-slack-intake",
    )
    assert isinstance(a2, Skip) and (
        a2.card.id,
        a2.reason,
        a2.runner,
        a2.skill_name,
    ) == ("task-0002", "no-slot", "amy-worker", "amy-ritual")
    assert isinstance(a3, Claim) and (a3.card.id, a3.runner, a3.skill_name) == (
        "task-0003",
        "amy-untrusted",
        "amy-untrusted-triage",
    )

    # Missing routed skill reports resolved skill_name and runner on Skip.
    (missing,) = plan_board(
        "build",
        wf,
        [card(1, card_type="slack-amy")],
        view(profiles=("amy-worker",)),
        Slots(4, {"amy-worker": 1}),
        lambda name: b"ok" if name == "amy-process" else None,
    )
    assert isinstance(missing, Skip)
    assert (missing.reason, missing.skill_name, missing.runner) == (
        "skill-missing",
        "amy-slack-intake",
        "amy-worker",
    )
