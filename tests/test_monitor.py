"""Periodic monitor loop, stall/recovery detection, ETA throttling, and 5-way safety."""

import asyncio
import io
import json
import os
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from kaban_dispatcher.activity import ActivityTracker
from kaban_dispatcher.adapters.base import ExitInfo, RunContext
from kaban_dispatcher.config import load_config, prepare_state_dir
from kaban_dispatcher.dispatch import Dispatcher
from kaban_dispatcher.errors import Refused, Transient
from kaban_dispatcher.held_run import HeldRun
from kaban_dispatcher.log import Log
from kaban_dispatcher.model import Card, Lane, Run, Workflow
from kaban_dispatcher.services import Services, StopState
from kaban_dispatcher.worktree import WorktreeManager
from tests.conftest import Folder, toml_text, wait_for
from tests.fake_kaban import FakeKaban
from tests.test_dispatch import started
from tests.test_worktree import init_repo

BASE_UTC = datetime(2026, 11, 29, 14, 0, 0, tzinfo=UTC)


class _MonitorFakeHandle:
    def __init__(
        self,
        activity: ActivityTracker,
        *,
        output_log: Path | None = None,
        worktree_path: Path | None = None,
    ) -> None:
        self.pid = 9999
        self.activity = activity
        self.output_log = output_log
        self.worktree_path = worktree_path
        self._done = asyncio.Event()

    async def wait(self) -> ExitInfo:
        await self._done.wait()
        return ExitInfo(exit_status=0, signal=None, seconds=1.0)

    async def terminate(self) -> None:
        self._done.set()

    async def kill(self) -> None:
        self._done.set()

    def alive(self) -> bool:
        return not self._done.is_set()


class _MonitorFakeAdapter:
    def check(self, profile: Any) -> list[Any]:
        return []

    async def start(self, ctx: RunContext) -> _MonitorFakeHandle:
        return _MonitorFakeHandle(ActivityTracker())

    def record_run(self, record: Path) -> None:
        return None

    async def leftover(self, record: Path) -> Any:
        raise AssertionError("unused")

    async def end_leftover(self, pgid: int, grace: float) -> bool:
        return False


class _MonitorFakeApi:
    def __init__(self) -> None:
        self.eta_calls: list[tuple[str, str, dict[str, Any]]] = []
        self.fail_next: Exception | None = None
        self.cards_by_board: dict[str, list[Card]] = {}

    async def cards(self, board: str) -> list[Card]:
        return list(self.cards_by_board.get(board, ()))

    async def set_card_eta(
        self,
        board: str,
        card: str,
        actor: str,
        *,
        eta: str | None = None,
        eta_status: str | None = None,
        eta_note: str | None = None,
    ) -> dict[str, Any]:
        if self.fail_next is not None:
            err = self.fail_next
            self.fail_next = None
            raise err
        payload = {
            "actor": actor,
            "eta": eta,
            "eta_status": eta_status,
            "eta_note": eta_note,
        }
        self.eta_calls.append((board, card, payload))
        return {"id": card, **payload}


def _make_dispatcher(
    tmp_path: Path,
    api: _MonitorFakeApi,
    *,
    stall_threshold: float = 300.0,
    monitor_interval: float = 30.0,
    max_runs: int = 5,
    max_parallel: int = 5,
) -> tuple[Dispatcher, io.StringIO]:
    (tmp_path / "skills").mkdir(exist_ok=True)
    (tmp_path / "skills" / "do-work.md").write_text("Do work.\n")
    script = tmp_path / "standin.sh"
    script.write_text("#!/bin/sh\nexit 0\n")
    script.chmod(0o755)
    cfg = tmp_path / "dispatcher.toml"
    cfg.write_text(
        toml_text(
            {
                "actor": "dispatcher",
                "max_runs": max_runs,
                "timing": {
                    "monitor_interval": monitor_interval,
                    "stall_threshold": stall_threshold,
                },
                "profiles": {
                    "stand-in": {
                        "command": [str(script)],
                        "reporter": "agent:stand-in",
                        "max_parallel": max_parallel,
                        "default_eta_seconds": 600.0,
                    }
                },
            }
        )
    )
    cfg.chmod(0o600)
    settings, secrets = load_config(cfg)
    prepare_state_dir(settings)
    stream = io.StringIO()
    services = Services(
        settings=settings,
        secrets=secrets,
        api=api,  # type: ignore[arg-type]
        log=Log(stream),
        adapter=_MonitorFakeAdapter(),
        stop=StopState(),
    )
    return Dispatcher(services), stream


def _make_held(
    disp: Dispatcher,
    card_id: str,
    tracker: ActivityTracker,
    *,
    output_log: Path | None = None,
    worktree_path: Path | None = None,
    started_wall: float | None = None,
) -> HeldRun:
    run = Run(
        id="r1",
        board="build",
        card=card_id,
        lane="work",
        lane_revision=2,
        state="running",
        skill="do-work",
        runner="stand-in",
        claimed_by="dispatcher",
        claimed="2026-11-29T14:00:00Z",
        end_reason=None,
        ended_by=None,
        raw={"id": "r1"},
    )
    held = HeldRun(
        disp.s,
        disp.s.settings.profiles["stand-in"],
        "do-work",
        b"Do work.\n",
        run,
        disp._held_done,
    )
    held.handle = _MonitorFakeHandle(
        tracker, output_log=output_log, worktree_path=worktree_path
    )
    held.started_mono = tracker.started_mono
    if started_wall is not None:
        held.started_wall = started_wall
    disp.held[("build", card_id)] = held
    return held


def _workflow() -> Workflow:
    return Workflow(
        lanes={
            "todo": Lane("todo", "queue", None, None),
            "work": Lane("work", "agent", "do-work", "stand-in"),
            "review": Lane("review", "gate", None, None),
            "done": Lane("done", "done", None, None),
        },
        dispatchers=("dispatcher",),
        outcomes={"work": {"done": "review"}},
        fingerprint="fp",
    )


def _events(stream: io.StringIO) -> list[dict[str, Any]]:
    return [json.loads(line) for line in stream.getvalue().splitlines() if line.strip()]


def test_monitor_tick_stall_recovery_and_throttling(tmp_path: Path) -> None:
    api = _MonitorFakeApi()
    disp, stream = _make_dispatcher(tmp_path, api, stall_threshold=300.0)
    disp.workflows["build"] = _workflow()
    disp._board_cards["build"] = [
        Card("task-0001", "build", "work", 2, (), None, None),
        Card("task-0002", "build", "work", 2, (), None, None),
        Card("task-0003", "build", "review", 1, (), None, None),
    ]
    tracker = ActivityTracker(started_mono=1000.0)
    _make_held(disp, "task-0001", tracker)

    async def main() -> None:
        # Tick 1: t=1030 -> pushes task-0001 (on-track) & task-0002 (queued)
        await disp._monitor_tick(
            now_mono=1030.0,
            now_utc=BASE_UTC + timedelta(seconds=30),
            now_wall=1030.0,
        )
        assert {(b, c) for b, c, _ in api.eta_calls} == {
            ("build", "task-0001"),
            ("build", "task-0002"),
        }
        by_card = {c: p for _, c, p in api.eta_calls}
        assert by_card["task-0001"]["eta_status"] == "on-track"
        assert by_card["task-0002"]["eta_status"] == "queued"
        api.eta_calls.clear()

        # Tick 2: t=1040 (10s later, same ETA, no step change) -> throttled!
        await disp._monitor_tick(
            now_mono=1040.0,
            now_utc=BASE_UTC + timedelta(seconds=40),
            now_wall=1040.0,
        )
        assert api.eta_calls == []

        # Tick 3: step update changes note meaningfully -> pushes immediately!
        tracker.record_step(5, "Step 5 · edit_file", now_mono=1045.0)
        await disp._monitor_tick(
            now_mono=1050.0,
            now_utc=BASE_UTC + timedelta(seconds=50),
            now_wall=1050.0,
        )
        assert len(api.eta_calls) == 1
        assert api.eta_calls[0][1] == "task-0001"
        assert "Step 5 · edit_file" in (api.eta_calls[0][2]["eta_note"] or "")
        api.eta_calls.clear()

        # Tick 4: t=1360 (idle=315s >= 300s) -> stuck + run.stalled logged once!
        await disp._monitor_tick(
            now_mono=1360.0,
            now_utc=BASE_UTC + timedelta(seconds=360),
            now_wall=1360.0,
        )
        by_card = {c: p for _, c, p in api.eta_calls}
        assert by_card["task-0001"]["eta_status"] == "stuck"
        stalled_ev = [e for e in _events(stream) if e["event"] == "run.stalled"]
        assert len(stalled_ev) == 1
        assert stalled_ev[0]["card"] == "task-0001"
        assert stalled_ev[0]["last_step"] == "Step 5 · edit_file"
        api.eta_calls.clear()

        # Tick 5: still stuck 10s later -> run.stalled NOT duplicated!
        await disp._monitor_tick(
            now_mono=1370.0,
            now_utc=BASE_UTC + timedelta(seconds=370),
            now_wall=1370.0,
        )
        assert len([e for e in _events(stream) if e["event"] == "run.stalled"]) == 1
        api.eta_calls.clear()

        # Tick 6: activity resumes -> recovers, logs run.recovered, pushes on-track!
        tracker.record_bytes(64, now_mono=1375.0)
        await disp._monitor_tick(
            now_mono=1380.0,
            now_utc=BASE_UTC + timedelta(seconds=380),
            now_wall=1380.0,
        )
        by_card = {c: p for _, c, p in api.eta_calls}
        assert by_card["task-0001"]["eta_status"] == "on-track"
        recovered_ev = [e for e in _events(stream) if e["event"] == "run.recovered"]
        assert len(recovered_ev) == 1
        assert recovered_ev[0]["card"] == "task-0001"

    asyncio.run(main())


def test_monitor_worktree_mtime_prevents_false_stall(tmp_path: Path) -> None:
    api = _MonitorFakeApi()
    disp, stream = _make_dispatcher(tmp_path, api, stall_threshold=300.0)
    disp.workflows["build"] = _workflow()
    repo = init_repo(tmp_path / "repo")

    start_wall = 2000.0
    tracker = ActivityTracker(started_mono=1000.0)
    _make_held(
        disp,
        "task-0001",
        tracker,
        worktree_path=repo,
        started_wall=start_wall,
    )

    # Simulate Claude editing a file in the worktree at wall=2340 while stdout is silent
    work_file = repo / "patch.py"
    work_file.write_text("print('hi')\n")
    os.utime(work_file, (2340.0, 2340.0))

    asyncio.run(
        disp._monitor_tick(
            now_mono=1350.0,  # 350s since start, 350s stdout idle
            now_utc=BASE_UTC + timedelta(seconds=350),
            now_wall=2350.0,  # only 10s since worktree edit!
        )
    )
    assert len(api.eta_calls) == 1
    assert api.eta_calls[0][2]["eta_status"] == "on-track"
    assert not [e for e in _events(stream) if e["event"] == "run.stalled"]


def test_monitor_api_errors_do_not_crash_and_retry(tmp_path: Path) -> None:
    api = _MonitorFakeApi()
    disp, stream = _make_dispatcher(tmp_path, api)
    disp.workflows["build"] = _workflow()
    tracker = ActivityTracker(started_mono=100.0)
    _make_held(disp, "task-0001", tracker)

    async def main() -> None:
        # Transient 503 fails push, logs request.failed, does NOT record as pushed
        api.fail_next = Transient(
            "PUT", "/api/v1/boards/build/cards/task-0001/eta", 503, "busy"
        )
        await disp._monitor_tick(
            now_mono=110.0,
            now_utc=BASE_UTC + timedelta(seconds=10),
            now_wall=110.0,
        )
        assert api.eta_calls == []
        assert any(e["event"] == "request.failed" for e in _events(stream))

        # Next tick retries and succeeds
        await disp._monitor_tick(
            now_mono=115.0,
            now_utc=BASE_UTC + timedelta(seconds=15),
            now_wall=115.0,
        )
        assert len(api.eta_calls) == 1

        # 404 is ignored quietly without crashing
        api.fail_next = Refused("PUT", "/eta", 404, {"error": "not found"})
        disp._pushed_eta.clear()
        await disp._monitor_tick(
            now_mono=120.0,
            now_utc=BASE_UTC + timedelta(seconds=20),
            now_wall=120.0,
        )
        assert len(api.eta_calls) == 1

    asyncio.run(main())


def test_held_done_records_history_for_done_and_needs_input_only(
    tmp_path: Path,
) -> None:
    api = _MonitorFakeApi()
    disp, _stream = _make_dispatcher(tmp_path, api)
    tracker = ActivityTracker(started_mono=100.0)

    h1 = _make_held(disp, "task-0001", tracker)
    h1.settled = True
    h1._final_state = "done"
    h1.duration_seconds = 180.0
    disp._held_done(h1)

    h2 = _make_held(disp, "task-0002", tracker)
    h2.settled = True
    h2._final_state = "needs-input"
    h2.duration_seconds = 240.0
    disp._held_done(h2)

    h3 = _make_held(disp, "task-0003", tracker)
    h3.settled = True
    h3._final_state = "failed"
    h3.duration_seconds = 50.0
    disp._held_done(h3)

    assert disp._eta_history.samples("work", "stand-in") == (180.0, 240.0)
    assert disp._eta_history.expected_seconds("work", "stand-in") == 210.0


def test_five_way_concurrent_worktrees_on_same_repo(tmp_path: Path) -> None:
    repo = init_repo(tmp_path / "repo")
    state_dir = tmp_path / "state"
    mgr = WorktreeManager()

    async def one(i: int) -> None:
        run_dir = tmp_path / f"run-{i}"
        run_dir.mkdir()
        info = await mgr.create(
            repo, state_dir, "build", f"task-{i:04d}", "r1", run_dir=run_dir
        )
        assert info.worktree.is_dir()
        assert (run_dir / "worktree.json").is_file()
        summary = await mgr.diff_summary(info)
        assert summary is not None and info.branch in summary
        cleaned = await mgr.cleanup(info, "done", "on-done")
        assert cleaned is True
        assert not info.worktree.exists()

    async def main() -> None:
        await asyncio.gather(*(one(i) for i in range(1, 6)))

    asyncio.run(main())


def test_five_way_concurrent_runs_and_live_etas(
    build: FakeKaban, folder: Folder
) -> None:
    go = folder.path / "go"
    program = started(
        folder,
        max_runs=5,
        plan=f"wait-file:{go};report:done;exit:0",
        timing={"monitor_interval": 1.0, "stall_threshold": 60.0},
        profile={"max_parallel": 5, "default_eta_seconds": 120.0},
    )

    # Move 7 cards into work: 5 should run concurrently, 2 should be queued with ETAs
    cards = [build.card_in("build", "work") for _ in range(7)]
    wait_for(lambda: len(folder.standin.starts()) == 5, timeout=8)

    # All 5 active runs get on-track ETAs and the 2 queued cards get queued ETAs
    def etas_populated() -> bool:
        with build.lock:
            board = build.boards["build"]
            statuses = [board.cards[c]["eta_status"] for c in cards]
        return statuses.count("on-track") == 5 and statuses.count("queued") == 2

    wait_for(etas_populated, timeout=6)

    # Release all runs; all 7 cards should complete and move to review cleanly
    go.write_text("go\n")
    wait_for(
        lambda: all(build.card_lane("build", c) == "review" for c in cards),
        timeout=10,
    )
    assert len(folder.standin.starts()) == 7

    # ETA history file should be persisted with 7 samples
    history_path = folder.path / "state" / "eta-history.json"
    wait_for(history_path.exists, timeout=5)
    data = json.loads(history_path.read_text())
    assert len(data["work:stand-in"]) == 7

    # Clean shutdown with no internal errors or unreported runs
    program.signal()
    assert program.wait(timeout=10) == 0
    assert program.events("run.internal-error") == []
    assert program.events("run.unreported") == []
