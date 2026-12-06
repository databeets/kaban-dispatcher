"""Parsed views of the server's answers."""

import pytest

from kaban_dispatcher.api import KabanApi
from kaban_dispatcher.errors import Malformed, Transient
from kaban_dispatcher.model import (
    Lane,
    SkillRoute,
    parse_card,
    parse_card_list,
    parse_identity,
    parse_run,
    parse_workflow,
)
from tests.fake_kaban import FakeKaban, Request, Respond, full_workflow, workflow_w
from tests.test_api import run


def test_parses_the_stand_in_answers(build: FakeKaban) -> None:
    card = build.card_in("build", "work", ai_budget_usd=2.5)
    claimed = build.claim("build", card, reporter="agent:stand-in")
    workflow = parse_workflow(build.boards["build"].workflow)
    assert workflow.lanes["work"].kind == "agent"
    assert workflow.lanes["todo"].skill is None
    assert workflow.dispatchers == ("dispatcher", "dispatcher-2")
    assert workflow.target("work", "needs-input") == "asked"
    assert workflow.target("todo", "done") is None
    status, listing = build.route(
        Request("GET", "/api/v1/boards/build/cards", "", {}, None, 0)
    )
    (parsed,) = parse_card_list(listing)
    assert (parsed.lane, parsed.lane_revision, parsed.ai_budget_usd) == ("work", 2, 2.5)
    assert parsed.run is not None and parsed.run.open and parsed.run.id == "r1"
    assert parse_run(claimed).claimed_by == "dispatcher"
    assert not parse_identity({"identity": False, "actor": None}).identity


def test_workflow_fingerprint_follows_the_definition() -> None:
    first = parse_workflow(full_workflow(workflow_w()))
    same = parse_workflow(full_workflow(workflow_w()))
    other = parse_workflow(full_workflow(workflow_w(outcomes={})))
    assert first.fingerprint == same.fingerprint != other.fingerprint


def test_card_without_lane_revision_is_refused(build: FakeKaban) -> None:
    build.card_in("build", "work")
    status, listing = build.route(
        Request("GET", "/api/v1/boards/build/cards", "", {}, None, 0)
    )
    del listing["cards"][0]["lane_revision"]
    with pytest.raises(Malformed):
        parse_card_list(listing)

    def hook(request: Request) -> Respond | None:
        return Respond(200, listing) if request.path.endswith("/cards") else None

    build.hook = hook
    with pytest.raises(Transient):
        run(KabanApi(build.url, None, 2).cards("build"))


@pytest.mark.parametrize(
    "answer",
    [
        {"identity": "yes"},
        {"identity": True, "actor": None},
        {"identity": True, "actor": 3},
    ],
)
def test_bad_identity_answers(answer: dict[str, object]) -> None:
    with pytest.raises(Malformed):
        parse_identity(answer)


def test_parse_card_type() -> None:
    base = {
        "id": "task-0001",
        "board": "build",
        "lane": "work",
        "lane_revision": 1,
        "depends_on": [],
        "run": None,
    }
    assert parse_card(base).type is None
    assert parse_card({**base, "type": None}).type is None
    assert parse_card({**base, "type": "slack-amy"}).type == "slack-amy"
    assert parse_card({**base, "type": 123}).type is None


def test_parse_card_source() -> None:
    base = {
        "id": "task-0001",
        "board": "build",
        "lane": "work",
        "lane_revision": 1,
        "depends_on": [],
        "run": None,
    }
    assert parse_card(base).source is None
    assert parse_card({**base, "source": None}).source is None
    assert parse_card({**base, "source": 42}).source is None
    assert parse_card({**base, "source": "slack://team/C123/p456"}).source == (
        "slack://team/C123/p456"
    )


def test_parse_workflow_skills_by_type_variants() -> None:
    empty_wf = parse_workflow(
        full_workflow(workflow_w(lane_work={"skills_by_type": None}))
    )
    assert empty_wf.lanes["work"].skills_by_type == ()

    empty_map_wf = parse_workflow(
        full_workflow(workflow_w(lane_work={"skills_by_type": {}}))
    )
    assert empty_map_wf.lanes["work"].skills_by_type == ()

    routed_wf = parse_workflow(
        full_workflow(
            workflow_w(
                lane_work={
                    "skill": "amy-process",
                    "runner": "amy-worker",
                    "skills_by_type": {
                        "slack-amy": "amy-slack-intake",
                        "duty:*": {"skill": "amy-ritual"},
                        "duty:morning": {
                            "skill": "amy-morning",
                            "runner": None,
                        },
                        "inbox:email": {
                            "skill": "amy-untrusted-triage",
                            "runner": "amy-untrusted",
                        },
                    },
                }
            )
        )
    )
    lane = routed_wf.lanes["work"]
    assert lane.skills_by_type == (
        ("slack-amy", SkillRoute("amy-slack-intake", None)),
        ("duty:*", SkillRoute("amy-ritual", None)),
        ("duty:morning", SkillRoute("amy-morning", None)),
        ("inbox:email", SkillRoute("amy-untrusted-triage", "amy-untrusted")),
    )
    assert lane.possible_runners() == frozenset({"amy-worker", "amy-untrusted"})
    assert lane.possible_skills() == frozenset(
        {
            "amy-process",
            "amy-slack-intake",
            "amy-ritual",
            "amy-morning",
            "amy-untrusted-triage",
        }
    )
    # Exact match beats earlier glob; globs run in declared order; others fall back.
    assert lane.resolve_skill_runner("slack-amy") == ("amy-slack-intake", "amy-worker")
    assert lane.resolve_skill_runner("duty:morning") == ("amy-morning", "amy-worker")
    assert lane.resolve_skill_runner("duty:evening") == ("amy-ritual", "amy-worker")
    assert lane.resolve_skill_runner("inbox:email") == (
        "amy-untrusted-triage",
        "amy-untrusted",
    )
    assert lane.resolve_skill_runner("other") == ("amy-process", "amy-worker")
    assert lane.resolve_skill_runner(None) == ("amy-process", "amy-worker")

    # Fingerprint reflects skills_by_type changes.
    plain_wf = parse_workflow(full_workflow(workflow_w()))
    assert routed_wf.fingerprint != plain_wf.fingerprint


def test_lane_possible_runners_and_skills_omit_none() -> None:
    lane = Lane(
        slug="work",
        kind="agent",
        skill=None,
        runner=None,
        skills_by_type=(("slack-amy", SkillRoute("amy-slack-intake", None)),),
    )
    assert lane.possible_runners() == frozenset()
    assert lane.possible_skills() == frozenset({"amy-slack-intake"})
    assert lane.resolve_skill_runner("slack-amy") == ("amy-slack-intake", None)


@pytest.mark.parametrize(
    "bad_routes",
    [
        ["not-a-dict"],
        {"": "amy-slack-intake"},
        {"slack-amy": 42},
        {"slack-amy": {}},
        {"slack-amy": {"skill": 123}},
        {"slack-amy": {"skill": "amy-slack-intake", "runner": 7}},
    ],
)
def test_bad_skills_by_type_raises_malformed(bad_routes: object) -> None:
    raw = full_workflow(workflow_w(lane_work={"skills_by_type": bad_routes}))
    with pytest.raises(Malformed):
        parse_workflow(raw)
