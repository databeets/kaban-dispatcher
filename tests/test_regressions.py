"""Regression tests for stale sweep snapshots, concurrent claims, and watch cleanup."""

import asyncio
import io
import threading
import time
from pathlib import Path
from typing import Any

import pytest

from kaban_dispatcher.adapters.base import ExitInfo, RunContext
from kaban_dispatcher.config import load_config, prepare_state_dir
from kaban_dispatcher.errors import Refused
from kaban_dispatcher.held_run import HeldRun
from kaban_dispatcher.log import Log
from kaban_dispatcher.model import OPEN_STATES, Lane, Run, Workflow
from kaban_dispatcher.services import Services, StopState
from tests.conftest import Folder, toml_text, wait_for
from tests.fake_kaban import FakeKaban, Request, Respond
from tests.test_dispatch import quiet, started


def test_stale_sweep_snapshot_does_not_kill_sse_claimed_run(
    build: FakeKaban, folder: Folder
) -> None:
    go = folder.path / "go"
    trigger_card = build.create_card("build")["id"]
    program = started(
        folder,
        plan=f"wait-file:{go};report:done;exit:0",
        timing={"sweep_interval": 600},
    )

    hold_started = threading.Event()
    release_hold = threading.Event()
    held_once: list[Request] = []

    def hook(request: Request) -> Respond | None:
        if (
            request.method == "GET"
            and request.path == "/api/v1/boards/build/cards"
            and not held_once
        ):
            held_once.append(request)
            status, body = build.route(request)
            hold_started.set()
            release_hold.wait(timeout=10)
            return Respond(status, body)
        return None

    build.hook = hook
    build.move("build", trigger_card, "done")
    assert hold_started.wait(timeout=5)

    card = build.card_in("build", "work")
    wait_for(
        lambda: (
            build.runs("build", card)
            and build.runs("build", card)[0]["state"] == "running"
        ),
        timeout=5,
    )
    start = wait_for(lambda: folder.standin.start_of(card), timeout=5)

    release_hold.set()
    program.wait_line("sweep.finished", timeout=5)
    quiet(0.3)
    assert build.runs("build", card)[0]["state"] == "running"

    go.write_text("")
    wait_for(lambda: build.card_lane("build", card) == "review", timeout=5)
    assert build.runs("build", card)[0]["state"] == "done"
    assert program.events("command.stopping", card=card) == []
    assert program.events("run.reported", card=card) == []
    assert folder.standin.signals(start["pid"]) == []


def test_slow_claim_does_not_stall_other_board(
    kaban: FakeKaban, folder: Folder
) -> None:
    kaban.create_board("aaa")
    kaban.create_board("bbb")
    card_a = kaban.card_in("aaa", "work")
    card_b = kaban.card_in("bbb", "work")

    aaa_started = threading.Event()
    aaa_release = threading.Event()

    def hook(request: Request) -> Respond | None:
        if request.method == "POST" and request.path == (
            f"/api/v1/boards/aaa/cards/{card_a}/runs"
        ):
            aaa_started.set()
            aaa_release.wait(timeout=8)
            return Respond(503, {"error": "slow"})
        return None

    kaban.hook = hook
    folder.config(plan="report:done;exit:0", profile={"max_parallel": 2})
    program = folder.run()
    assert aaa_started.wait(timeout=5)
    wait_for(lambda: kaban.card_lane("bbb", card_b) == "review", timeout=3)
    assert kaban.runs("aaa", card_a) == []

    aaa_release.set()
    program.wait_line("sweep.finished", timeout=8)
    assert program.events("claim.given-up", board="aaa", card=card_a)


def test_concurrent_claims_respect_slots_across_boards(
    kaban: FakeKaban, folder: Folder
) -> None:
    kaban.create_board("aaa")
    kaban.create_board("bbb")
    card_a = kaban.card_in("aaa", "work")
    card_b = kaban.card_in("bbb", "work")

    aaa_started = threading.Event()
    aaa_release = threading.Event()
    fail_once = [True]

    def hook(request: Request) -> Respond | None:
        if (
            fail_once[0]
            and request.method == "POST"
            and request.path == f"/api/v1/boards/aaa/cards/{card_a}/runs"
        ):
            aaa_started.set()
            aaa_release.wait(timeout=8)
            return Respond(503, {"error": "slow"})
        return None

    kaban.hook = hook
    folder.config(
        plan="report:done;exit:0",
        profile={"max_parallel": 1},
        timing={"sweep_interval": 1},
    )
    program = folder.run()
    assert aaa_started.wait(timeout=5)
    program.wait_line("card.skipped", board="bbb", card=card_b, reason="no-slot")
    assert kaban.runs("bbb", card_b) == []

    fail_once[0] = False
    aaa_release.set()
    program.wait_line("sweep.finished", timeout=8)
    wait_for(lambda: kaban.card_lane("aaa", card_a) == "review", timeout=5)
    wait_for(lambda: kaban.card_lane("bbb", card_b) == "review", timeout=5)


def test_concurrent_claims_on_same_board(build: FakeKaban, folder: Folder) -> None:
    card1 = build.card_in("build", "work")
    card2 = build.card_in("build", "work")
    c1_started = threading.Event()
    c1_release = threading.Event()

    def hook(request: Request) -> Respond | None:
        if request.method == "POST" and request.path == (
            f"/api/v1/boards/build/cards/{card1}/runs"
        ):
            c1_started.set()
            c1_release.wait(timeout=8)
            return Respond(503, {"error": "slow"})
        return None

    build.hook = hook
    folder.config(plan="report:done;exit:0", profile={"max_parallel": 2})
    program = folder.run()
    assert c1_started.wait(timeout=5)
    wait_for(lambda: build.card_lane("build", card2) == "review", timeout=3)
    assert build.runs("build", card1) == []
    c1_release.set()
    program.wait_line("sweep.finished", timeout=8)


class _FakeHandle:
    def __init__(self, allow_exit: asyncio.Event | None = None) -> None:
        self.pid = 4242
        self._allow_exit = allow_exit or asyncio.Event()
        self.terminated = False
        self.killed = False
        self.wait_cancelled = False
        self.wait_done = False

    async def wait(self) -> ExitInfo:
        try:
            await self._allow_exit.wait()
            return ExitInfo(exit_status=0, signal=None, seconds=0.1)
        except asyncio.CancelledError:
            self.wait_cancelled = True
            raise
        finally:
            self.wait_done = True

    async def terminate(self) -> None:
        self.terminated = True
        self._allow_exit.set()

    async def kill(self) -> None:
        self.killed = True
        self._allow_exit.set()

    def alive(self) -> bool:
        return not self._allow_exit.is_set()


class _FakeAdapter:
    def __init__(self, handle: _FakeHandle) -> None:
        self.handle = handle

    def check(self, profile: Any) -> list[Any]:
        return []

    async def start(self, ctx: RunContext) -> _FakeHandle:
        return self.handle

    def record_run(self, record: Path) -> None:
        return None

    async def leftover(self, record: Path) -> Any:
        raise AssertionError("unused")

    async def end_leftover(self, pgid: int, grace: float) -> bool:
        return False


class _FakeApi:
    def __init__(
        self, run_state: str = "running", end_reason: str | None = None
    ) -> None:
        self.run_state = run_state
        self.end_reason = end_reason
        self.ended_by: str | None = None
        self.reports: list[tuple[str, str | None]] = []
        self.moves: list[str] = []

    def _make_run(self) -> Run:
        raw = {
            "id": "r1",
            "board": "build",
            "card": "task-0001",
            "lane": "work",
            "lane_revision": 2,
            "state": self.run_state,
            "skill": "do-work",
            "runner": "stand-in",
            "claimed_by": "dispatcher",
            "claimed": "2026-11-28T10:00:00Z",
            "end_reason": self.end_reason,
            "ended_by": self.ended_by,
        }
        return Run(
            id="r1",
            board="build",
            card="task-0001",
            lane="work",
            lane_revision=2,
            state=self.run_state,
            skill="do-work",
            runner="stand-in",
            claimed_by="dispatcher",
            claimed="2026-11-28T10:00:00Z",
            end_reason=self.end_reason,
            ended_by=self.ended_by,
            raw=raw,
        )

    async def card(self, board: str, card: str) -> dict[str, Any]:
        return {"id": card, "board": board, "lane": "work", "body": ""}

    async def run(self, board: str, card: str, run: str) -> Run:
        return self._make_run()

    async def report(
        self,
        board: str,
        card: str,
        run: str,
        actor: str,
        state: str,
        note: str | None,
    ) -> Run:
        if self.run_state not in OPEN_STATES:
            raise Refused(
                "POST",
                f"/api/v1/boards/{board}/cards/{card}/runs/{run}/report",
                409,
                {"error": "the run has ended", "reason": "run-ended"},
            )
        self.reports.append((state, note))
        self.run_state = state
        return self._make_run()

    async def workflow(self, board: str) -> Workflow:
        return Workflow(
            lanes={"work": Lane("work", "agent", "do-work", "stand-in")},
            dispatchers=("dispatcher",),
            outcomes={"work": {"done": "review", "failed": "broken"}},
            fingerprint="fp",
        )

    async def move(
        self, board: str, card: str, actor: str, lane: str, lane_revision: int
    ) -> dict[str, Any]:
        self.moves.append(lane)
        return {"id": card, "lane": lane}


def _held_fixture(
    tmp_path: Path, api: _FakeApi, handle: _FakeHandle
) -> tuple[HeldRun, io.StringIO]:
    (tmp_path / "skills").mkdir(exist_ok=True)
    (tmp_path / "skills" / "do-work.md").write_text("Do it.\n")
    (tmp_path / "standin.sh").write_text("#!/bin/sh\nexit 0\n")
    (tmp_path / "standin.sh").chmod(0o755)
    config_path = tmp_path / "dispatcher.toml"
    config_path.write_text(
        toml_text(
            {
                "actor": "dispatcher",
                "timing": {
                    "request_timeout": 1,
                    "exit_grace": 0.05,
                    "kill_grace": 0.1,
                    "stop_timeout": 1,
                },
                "profiles": {
                    "stand-in": {
                        "command": [str(tmp_path / "standin.sh")],
                        "reporter": "agent:stand-in",
                        "timeout": 5,
                    }
                },
            }
        )
    )
    config_path.chmod(0o600)
    settings, secrets = load_config(config_path)
    prepare_state_dir(settings)
    stream = io.StringIO()
    services = Services(
        settings=settings,
        secrets=secrets,
        api=api,  # type: ignore[arg-type]
        log=Log(stream),
        adapter=_FakeAdapter(handle),
        stop=StopState(),
    )
    run = api._make_run()
    held = HeldRun(
        services,
        settings.profiles["stand-in"],
        "do-work",
        b"Do it.\n",
        run,
        lambda _held: None,
    )
    return held, stream


def test_mark_ended_on_still_open_run_does_not_kill_or_fail(tmp_path: Path) -> None:
    allow_exit = asyncio.Event()
    handle = _FakeHandle(allow_exit)
    api = _FakeApi(run_state="running")
    held, _stream = _held_fixture(tmp_path, api, handle)

    async def main() -> None:
        task = asyncio.create_task(held.life())
        await asyncio.sleep(0.05)
        held.mark_ended()
        await asyncio.sleep(0.15)
        assert not handle.terminated
        assert not handle.killed
        assert not task.done()
        api.run_state = "done"
        api.end_reason = "reported"
        api.ended_by = "agent:stand-in"
        allow_exit.set()
        await task

    asyncio.run(main())
    assert [state for state, _ in api.reports] == ["running"]
    assert api.moves == ["review"]


def test_run_ended_branch_never_misreports_open_run_as_failed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    handle = _FakeHandle()
    api = _FakeApi(run_state="running")
    held, _stream = _held_fixture(tmp_path, api, handle)

    async def fake_watch(self: HeldRun, _handle: Any) -> tuple[str | None, ExitInfo]:
        return "run-ended", ExitInfo(exit_status=None, signal="SIGTERM", seconds=0.1)

    monkeypatch.setattr(HeldRun, "_watch", fake_watch)
    asyncio.run(held.life())
    assert held.settled is True
    assert [state for state, _ in api.reports] == ["running"]
    assert api.moves == []


def test_run_ended_branch_moves_actually_ended_run(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    handle = _FakeHandle()
    api = _FakeApi(run_state="running")
    held, _stream = _held_fixture(tmp_path, api, handle)

    async def fake_watch(self: HeldRun, _handle: Any) -> tuple[str | None, ExitInfo]:
        await asyncio.sleep(0)
        api.run_state = "failed"
        api.end_reason = "reported"
        api.ended_by = "owner"
        return "run-ended", ExitInfo(exit_status=None, signal="SIGTERM", seconds=0.1)

    monkeypatch.setattr(HeldRun, "_watch", fake_watch)
    asyncio.run(held.life())
    assert held.settled is True
    assert [state for state, _ in api.reports] == ["running"]
    assert api.moves == ["broken"]


def test_watch_cancels_and_awaits_exit_task_on_cancel(tmp_path: Path) -> None:
    handle = _FakeHandle()
    api = _FakeApi(run_state="running")
    held, _stream = _held_fixture(tmp_path, api, handle)

    async def main() -> None:
        task = asyncio.create_task(held._watch(handle))
        await asyncio.sleep(0.05)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        current = asyncio.current_task()
        stray = [t for t in asyncio.all_tasks() if t is not current]
        assert stray == []
        assert time.monotonic() >= 0

    asyncio.run(main())
    assert handle.wait_cancelled is True
    assert handle.wait_done is True
