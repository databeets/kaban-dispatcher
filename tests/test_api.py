"""The API client against the stand-in server: requests, headers, errors, time limit."""

import asyncio
import time
from collections.abc import Awaitable, Iterator

import pytest

from kaban_dispatcher.api import KabanApi
from kaban_dispatcher.errors import Refused, TokenRefused, Transient
from tests.conftest import make_token
from tests.fake_kaban import FakeKaban, HoldAnswer, Request, Respond
from tests.test_cli import free_port


def run[T](work: Awaitable[T]) -> T:
    async def main() -> T:
        return await work

    return asyncio.run(main())


@pytest.fixture
def token() -> str:
    return make_token()


@pytest.fixture
def identity(token: str) -> Iterator[FakeKaban]:
    server = FakeKaban(tokens={token: "dispatcher"}).start()
    server.create_board("build")
    yield server
    server.stop()


def test_every_request(identity: FakeKaban, token: str) -> None:
    kaban = identity
    card = kaban.card_in("build", "work")
    api = KabanApi(kaban.url + "/", token, 2)
    assert run(api.boards()) == ["build"]
    assert run(api.whoami()).actor == "dispatcher"
    workflow = run(api.workflow("build"))
    assert workflow.lanes["work"].runner == "stand-in"
    assert workflow.target("work", "done") == "review"
    cards = run(api.cards("build"))
    assert [c.id for c in cards] == [card] and cards[0].lane_revision == 2
    assert run(api.card("build", card))["body"] == ""
    claimed = run(api.claim("build", card, "dispatcher", 2, "agent:stand-in"))
    assert claimed.id == "r1" and claimed.state == "claimed"
    assert run(api.run("build", card, "r1")).claimed_by == "dispatcher"
    note = "kaban-dispatcher: a note."
    reported = run(api.report("build", card, "r1", "dispatcher", "failed", note))
    assert reported.state == "failed"
    moved = run(api.move("build", card, "dispatcher", "broken", 2))
    assert moved["lane"] == "broken"
    requests = [(r.method, r.path, r.body) for r in kaban.requests]
    base = f"/api/v1/boards/build/cards/{card}"
    assert requests == [
        ("GET", "/api/v1/boards", None),
        ("GET", "/api/v1/whoami", None),
        ("GET", "/api/v1/boards/build/workflow", None),
        ("GET", "/api/v1/boards/build/cards", None),
        ("GET", base, None),
        (
            "POST",
            f"{base}/runs",
            {"actor": "dispatcher", "lane_revision": 2, "reporter": "agent:stand-in"},
        ),
        ("GET", f"{base}/runs/r1", None),
        (
            "POST",
            f"{base}/runs/r1/report",
            {"actor": "dispatcher", "state": "failed", "note": note},
        ),
        (
            "POST",
            f"{base}/move",
            {"lane": "broken", "actor": "dispatcher", "lane_revision": 2},
        ),
    ]
    for request in kaban.requests:
        header = request.headers.get("authorization")
        if request.method == "POST" or request.path == "/api/v1/whoami":
            assert header == f"Bearer {token}"
            if request.method == "POST":
                assert request.headers["content-type"] == "application/json"
        else:
            assert header is None


def test_no_connection() -> None:
    api = KabanApi(f"http://127.0.0.1:{free_port()}", None, 2)
    with pytest.raises(Transient) as caught:
        run(api.boards())
    assert caught.value.status is None


def answer_with(kaban: FakeKaban, status: int, body: object) -> None:
    def hook(request: Request) -> Respond | None:
        return Respond(status, body) if request.path == "/api/v1/boards" else None

    kaban.hook = hook


def test_server_error_is_passing_trouble(kaban: FakeKaban) -> None:
    answer_with(kaban, 503, {"error": "busy"})
    with pytest.raises(Transient) as caught:
        run(KabanApi(kaban.url, None, 2).boards())
    assert caught.value.status == 503


def test_html_is_passing_trouble(kaban: FakeKaban) -> None:
    answer_with(kaban, 200, b"<html>hello</html>")
    with pytest.raises(Transient):
        run(KabanApi(kaban.url, None, 2).boards())


def test_401_is_a_refused_token(kaban: FakeKaban) -> None:
    answer_with(kaban, 401, {"error": "no"})
    seen: list[tuple[str, str]] = []
    api = KabanApi(
        kaban.url, None, 2, on_token_refused=lambda m, p: seen.append((m, p))
    )
    with pytest.raises(TokenRefused):
        run(api.boards())
    assert seen == [("GET", "/api/v1/boards")]


def test_other_4xx_is_refused_with_its_body(build: FakeKaban) -> None:
    card = build.create_card("build")["id"]
    with pytest.raises(Refused) as caught:
        run(KabanApi(build.url, None, 2).claim("build", card, "dispatcher", 1, "a:b"))
    assert caught.value.status == 409
    assert caught.value.reason == "not-agent-lane"


def test_malformed_answer_is_passing_trouble(kaban: FakeKaban) -> None:
    answer_with(kaban, 200, {"boards": [{"name": "no key"}]})
    with pytest.raises(Transient):
        run(KabanApi(kaban.url, None, 2).boards())


def test_slow_answer_fails_within_the_time_limit(kaban: FakeKaban) -> None:
    kaban.hook = lambda request: HoldAnswer(3)
    began = time.monotonic()
    with pytest.raises(Transient) as caught:
        run(KabanApi(kaban.url, None, 1).boards())
    assert time.monotonic() - began < 1.5
    assert caught.value.status is None


def test_no_redirect_followed(kaban: FakeKaban) -> None:
    def hook(request: Request) -> Respond | None:
        return Respond(302, {"error": "elsewhere"})

    kaban.hook = hook
    with pytest.raises(Transient):
        run(KabanApi(kaban.url, None, 2).boards())
    assert len(kaban.requests) == 1


def test_set_card_eta_with_auth_and_no_revision_bump(
    identity: FakeKaban, token: str
) -> None:
    card = identity.card_in("build", "work")
    before_rev = identity.card_state("build", card)[1]["revision"]
    api = KabanApi(identity.url, token, 2)
    ans = run(
        api.set_card_eta(
            "build",
            card,
            "dispatcher",
            eta="2026-11-29T15:00:00Z",
            eta_status="on-track",
            eta_note="Step 3 · edit_file (2m elapsed)",
        )
    )
    assert ans["eta"] == "2026-11-29T15:00:00Z"
    assert ans["eta_status"] == "on-track"
    assert ans["eta_note"] == "Step 3 · edit_file (2m elapsed)"
    assert ans["revision"] == before_rev
    put_req = identity.seen("PUT", f"/api/v1/boards/build/cards/{card}/eta")
    assert len(put_req) == 1
    assert put_req[0].headers.get("authorization") == f"Bearer {token}"
    assert put_req[0].body == {
        "actor": "dispatcher",
        "eta": "2026-11-29T15:00:00Z",
        "eta_status": "on-track",
        "eta_note": "Step 3 · edit_file (2m elapsed)",
    }
