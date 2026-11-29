"""Parsed views of the server's answers."""

import pytest

from kaban_dispatcher.api import KabanApi
from kaban_dispatcher.errors import Malformed, Transient
from kaban_dispatcher.model import (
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
