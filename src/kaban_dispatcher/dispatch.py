"""The dispatcher: events, sweeps, claims, slots, held runs, catch-up and lost runs."""

import asyncio
import contextlib
import os
import stat
import time
from collections.abc import Coroutine
from pathlib import Path
from typing import Any

from kaban_dispatcher.adapters.base import InvalidRecord
from kaban_dispatcher.errors import ReadRefused, Refused, TokenRefused, Transient
from kaban_dispatcher.held_run import LOST, RESTARTED, Cause, HeldRun, report_failed
from kaban_dispatcher.log import DEFAULT_DEDUP_LIMIT, BoundedSet
from kaban_dispatcher.model import (
    OPEN_STATES,
    Card,
    Lane,
    Run,
    Workflow,
    parse_run_summary,
)
from kaban_dispatcher.outcomes import (
    Ended,
    ended_from_run,
    log_run_ended,
    outcome_move,
)
from kaban_dispatcher.rules import (
    CardKey,
    CatchUp,
    Claim,
    RunKey,
    Skip,
    Slots,
    View,
    VisitKey,
    plan_board,
    safe_skill_name,
    served_lane,
)
from kaban_dispatcher.rundir import process_record_path
from kaban_dispatcher.services import Services, Where
from kaban_dispatcher.stream import StreamSupervisor

MAX_SKILL_BYTES = 1_048_576
_MAX_CONCURRENT_CLAIMS = 16


def read_skill(skills_dir: Path, name: str | None) -> bytes | None:
    """The skill file's bytes, empty for a lane without a skill, None when missing."""
    if name is None:
        return b""
    if not safe_skill_name(name):
        return None
    path = skills_dir / f"{name}.md"
    try:
        info = os.stat(path)
        if not stat.S_ISREG(info.st_mode) or info.st_size > MAX_SKILL_BYTES:
            return None
        with path.open("rb") as file:
            data = file.read(MAX_SKILL_BYTES + 1)
    except OSError:
        return None
    return None if len(data) > MAX_SKILL_BYTES else data


class _SweepFailed(Exception):
    pass


class Dispatcher:
    def __init__(self, services: Services) -> None:
        self.s = services
        self.held: dict[CardKey, HeldRun] = {}
        self.reserved: dict[
            CardKey, str
        ] = {}  # profile of each claim in flight or held
        self.claiming: set[CardKey] = set()
        self.attempted: BoundedSet[VisitKey] = BoundedSet(DEFAULT_DEDUP_LIMIT)
        self.given_up: BoundedSet[VisitKey] = BoundedSet(
            DEFAULT_DEDUP_LIMIT
        )  # claims that met trouble twice
        self.pending_records: set[str] = set()  # records kept for passing trouble
        self._records_read = False
        self.caught_up: BoundedSet[RunKey] = BoundedSet(DEFAULT_DEDUP_LIMIT)
        self.lost_reported: BoundedSet[RunKey] = BoundedSet(DEFAULT_DEDUP_LIMIT)
        self.workflows: dict[str, Workflow] = {}
        self.dropped: set[str] = set()
        self.missing: set[str] = set()
        self.held_tasks: set[asyncio.Task[None]] = set()
        self.work_tasks: set[asyncio.Task[Any]] = set()  # claims, lost runs, catch-ups
        self.event_tasks: set[asyncio.Task[None]] = set()
        self._sweep_pending: tuple[str, set[str] | None] | None = None
        self._sweep_wake = asyncio.Event()
        self._interval: asyncio.Task[None] | None = None
        self._unreported = 0
        self._seq = 0
        self._held_seq: dict[RunKey, int] = {}
        self._claim_sem = asyncio.Semaphore(_MAX_CONCURRENT_CLAIMS)

    # -- running -------------------------------------------------------------

    async def run(self) -> int:
        """Serve until a stop is asked for, then stop; return the exit status."""
        asyncio.get_running_loop().set_exception_handler(self._loop_error)
        timing = self.s.settings.timing
        supervisor = StreamSupervisor(
            self.s.settings.server.base_url,
            timing.request_timeout,
            timing.stream_silence,
            self.s.backoff(),
            self.s.log,
            self._on_connected,
            self._on_event,
        )
        stream_task = self._guarded(supervisor.run())
        sweeper = self._guarded(self._sweeper())
        await self.s.stop.event.wait()
        supervisor.close()
        for task in (stream_task, sweeper, self._interval, *self.event_tasks):
            if task is not None:
                task.cancel()
        await self._finish()
        if self.s.stop.token_refused:
            return 5
        if self._unreported or self.s.stop.internal_error:
            return 1
        return 0

    def _guarded(self, work: Coroutine[Any, Any, Any]) -> asyncio.Task[Any]:
        """A task whose unexpected error stops the program as an internal error."""

        async def guard() -> Any:
            try:
                return await work
            except asyncio.CancelledError:
                raise
            except TokenRefused:
                return None
            except Exception as error:  # the top-level handler
                self.internal_error(error)
                return None

        return asyncio.create_task(guard())

    def _loop_error(
        self, loop: asyncio.AbstractEventLoop, context: dict[str, Any]
    ) -> None:
        """An error no task handled: stop as for an internal error, in JSON only."""
        error = context.get("exception")
        if not isinstance(error, BaseException):
            error = RuntimeError(str(context.get("message", "unknown loop error")))
        self.internal_error(error)

    def internal_error(self, error: BaseException) -> None:
        stop = self.s.stop
        stop.internal_error = True
        if stop.stopping:
            return
        stop.reason = "internal-error"
        stop.deadline = time.monotonic() + self.s.settings.timing.stop_timeout
        self.s.log.emit(
            "dispatcher.stopping",
            f"stopping after an internal error: {type(error).__name__}: {error}",
            level="error",
            reason="internal-error",
            signal=None,
        )
        stop.event.set()

    async def _finish(self) -> None:
        """Let held runs end and report until the stop deadline, then give up."""
        stop = self.s.stop
        assert stop.deadline is not None
        while True:
            pending = {
                task for task in self.held_tasks | self.work_tasks if not task.done()
            }
            left = stop.deadline - time.monotonic()
            if not pending or left <= 0:
                break
            await asyncio.wait(
                pending, timeout=left, return_when=asyncio.FIRST_COMPLETED
            )
        for held in list(self.held.values()):
            if held.handle is not None and held.handle.alive():
                await held.handle.kill()
        leftover = self.held_tasks | self.work_tasks
        for task in leftover:
            task.cancel()
        if leftover:
            await asyncio.wait(leftover, timeout=1)

    def kill_all(self) -> None:
        """Kill every command's process group at once (a second stop signal)."""
        self.s.stop.kill_now.set()
        for held in self.held.values():
            if held.handle is not None:
                asyncio.ensure_future(held.handle.kill())

    # -- stream and events ---------------------------------------------------

    def _on_connected(self, first: bool) -> None:
        if first:
            self.request_sweep("start")
            self._interval = self._guarded(self._interval_sweeps())
        else:
            self.request_sweep("reconnect")

    async def _interval_sweeps(self) -> None:
        while True:
            await asyncio.sleep(self.s.settings.timing.sweep_interval)
            self.request_sweep("interval")

    def _on_event(self, kind: str, event: dict[str, Any]) -> None:
        board = event.get("board")
        card = event.get("card")
        if not isinstance(board, str):
            return
        if kind == "run.changed" and isinstance(card, str):
            held = self.held.get((board, card))
            if (
                held is not None
                and event.get("run") == held.run_id
                and event.get("state") not in OPEN_STATES
            ):
                state = event.get("state")
                held.mark_ended(
                    state if isinstance(state, str) else None,
                    confirmed=isinstance(state, str),
                )
            return
        if not self.s.settings.serves_board(board):
            return
        if kind == "board.deleted":
            self.drop_board(board)
        elif kind == "workflow.replaced":
            self.workflows.pop(board, None)
            self.request_sweep("workflow-replaced", {board})
        elif kind == "card.moved" and isinstance(card, str):
            self.dropped.discard(board)
            held = self.held.get((board, card))
            if held is not None and event.get("lane") != held.lane:
                held.mark_ended()
            lane = event.get("lane")
            if isinstance(lane, str):
                self._spawn_event(self._card_moved(board, card, lane))
        elif kind == "card.updated" and isinstance(card, str):
            fields = event.get("fields")
            if isinstance(fields, list) and "depends_on" in fields:
                self._spawn_event(self._check_card(board, card))

    def _spawn_event(self, work: Coroutine[Any, Any, None]) -> None:
        task = self._guarded(work)
        self.event_tasks.add(task)
        task.add_done_callback(self.event_tasks.discard)

    async def _card_moved(self, board: str, card: str, lane: str) -> None:
        workflow = self.workflows.get(board)
        if workflow is None:
            workflow = await self._read_workflow(board)
            if workflow is None:
                return
        if workflow.lane_kind(lane) == "done":
            self.request_sweep("done-lane", {board})
        if served_lane(workflow, lane, self.s.settings.profiles) is not None:
            await self._check_card(board, card)

    async def _check_card(self, board: str, card: str) -> None:
        """Apply the candidate rules to one card, after an event about it."""
        if self.s.stop.stopping or board in self.dropped:
            return
        try:
            cards = await self.s.api.cards(board)
        except (Transient, Refused) as error:
            if not (isinstance(error, Refused) and error.status == 404):
                self.s.request_failed(error, None, board=board, card=card)
            return
        workflow = await self._served_workflow(board)
        if workflow is None:
            return
        await self._act(board, workflow, cards, only=card)

    def drop_board(self, board: str) -> None:
        self.workflows.pop(board, None)
        self.dropped.add(board)
        self.missing.discard(board)
        if self._sweep_pending is not None:
            trigger, boards = self._sweep_pending
            if boards is not None:
                boards.discard(board)
                if not boards:
                    self._sweep_pending = None
        for held in self.held.values():
            if held.board == board:
                held.drop_board()
        self.s.log.emit("board.dropped", "the board was deleted; dropped", board=board)

    # -- sweeps --------------------------------------------------------------

    def request_sweep(self, trigger: str, boards: set[str] | None = None) -> None:
        if self.s.stop.stopping:
            return
        if self._sweep_pending is None:
            self._sweep_pending = (trigger, None if boards is None else set(boards))
        else:
            first, pending = self._sweep_pending
            merged = None if pending is None or boards is None else pending | boards
            self._sweep_pending = (first, merged)
        self._sweep_wake.set()

    async def _sweeper(self) -> None:
        while True:
            await self._sweep_wake.wait()
            self._sweep_wake.clear()
            pending = self._sweep_pending
            self._sweep_pending = None
            if pending is None or self.s.stop.stopping:
                continue
            await self.sweep(*pending)

    async def sweep(self, trigger: str, boards: set[str] | None) -> None:
        log = self.s.log
        log.emit("sweep.started", f"sweep ({trigger})", trigger=trigger)
        if trigger == "start" and not self._records_read:
            # After the stream is connected, before the start-up sweep's claims.
            self._records_read = True
            await self.clear_records()
        elif self.pending_records:
            await self.clear_records(set(self.pending_records))
        try:
            claimed = await self._sweep(trigger, boards)
        except _SweepFailed:
            log.emit(
                "sweep.failed", "the sweep met trouble with the server; it ends here"
            )
            return
        log.emit("sweep.finished", f"sweep done; claimed {claimed}", claimed=claimed)

    async def _sweep(self, trigger: str, boards: set[str] | None) -> int:
        try:
            keys = await self.s.api.boards()
        except (Transient, Refused) as error:
            self.s.request_failed(error, None)
            raise _SweepFailed() from None
        self._note_missing(set(keys))
        targets = [key for key in keys if boards is None or key in boards]
        lost = RESTARTED if trigger == "start" else LOST
        claim_tasks: list[asyncio.Task[bool]] = []
        for board in targets:
            if self.s.stop.stopping:
                break
            claim_tasks.extend(await self._sweep_board(board, lost))
        return await self._await_claims(claim_tasks)

    def _note_missing(self, listed: set[str]) -> None:
        for board in listed:
            self.dropped.discard(board)
            self.missing.discard(board)
        for board in self.s.settings.boards or ():
            if board in listed or board in self.dropped or board in self.missing:
                continue
            self.missing.add(board)
            self.s.log.emit(
                "board.skipped",
                "the board named in the configuration is not on the server",
                board=board,
                reason="board-missing",
            )

    def _board_missing(self, board: str) -> None:
        if board in self.dropped or board in self.missing:
            return
        self.missing.add(board)
        self.s.log.emit(
            "board.skipped",
            "the board is not on the server",
            board=board,
            reason="board-missing",
        )

    async def _sweep_board(self, board: str, lost: Cause) -> list[asyncio.Task[bool]]:
        self._seq += 1
        snapshot_seq = self._seq
        try:
            cards = await self.s.api.cards(board)
        except Transient as error:
            self.s.request_failed(error, None, board=board)
            raise _SweepFailed() from None
        except Refused as refused:
            if refused.status != 404:
                # Refused, not passing trouble: this sweep moves on to the next board.
                self.s.request_failed(refused, None, board=board)
                return []
            if self.s.settings.serves_board(board):
                self._board_missing(board)
            return []
        self._watch_held(board, cards, snapshot_seq)
        self._clear_lost(board, cards, lost)
        if not self.s.settings.serves_board(board) or board in self.dropped:
            return []
        try:
            workflow = await self._served_workflow(board, failing=True)
        except Transient:
            raise _SweepFailed() from None
        if workflow is None:
            return []
        return self._schedule_actions(board, workflow, cards)

    def _watch_held(
        self, board: str, cards: list[Card], snapshot_seq: int | None = None
    ) -> None:
        """Flag held runs that the card list shows ended or no longer the visit's."""
        by_id = {card.id: card for card in cards}
        for (held_board, card_id), held in self.held.items():
            if held_board != board:
                continue
            if snapshot_seq is not None and snapshot_seq < self._held_seq.get(
                (held.board, held.card, held.run_id), 0
            ):
                continue
            card = by_id.get(card_id)
            run = None if card is None else card.run
            if run is None or run.id != held.run_id:
                held.mark_ended()
            elif not run.open:
                held.mark_ended(run.state, confirmed=True)

    def _clear_lost(self, board: str, cards: list[Card], cause: Cause) -> None:
        """Report `failed` its own open runs that it does not hold."""
        for card in cards:
            run = card.run
            key = (board, card.id)
            if run is None or not run.open or run.claimed_by != self.s.settings.actor:
                continue
            if key in self.held or key in self.claiming:
                continue
            if (board, card.id, card.lane_revision) in self.given_up:
                continue  # its own given-up claim: the next claim adopts it
            run_key = (board, card.id, run.id)
            if run_key in self.lost_reported:
                continue
            self.lost_reported.add(run_key)
            self.caught_up.add(run_key)
            self._spawn_work(self._report_lost(board, card.id, run.id, cause))

    async def _report_lost(self, board: str, card: str, run: str, cause: Cause) -> None:
        # Whatever sweep finds the run: a command left by a killed dispatcher is
        # ended before its run is reported.
        await self._end_leftover(board, card, run, cause.reason)
        try:
            final = await report_failed(
                self.s, board, card, run, cause, read_first=False
            )
        except ReadRefused:
            self.lost_reported.discard((board, card, run))  # the next sweep tries again
            self.caught_up.discard((board, card, run))
            return
        if final is None:
            return
        ended = ended_from_run(final)
        log_run_ended(self.s, ended)
        await outcome_move(self.s, ended, lambda: board in self.dropped)

    async def _end_leftover(self, board: str, card: str, run: str, reason: str) -> None:
        """End the command an earlier, killed dispatcher left running for a run.

        `reason` is `restarted` at the start-up sweep, `lost` at a later one. The
        record is removed afterwards: the run's handling ends here.
        """
        try:
            record = process_record_path(self.s.settings.state_dir, board, card, run)
        except OSError:
            return
        await self._end_record(record, board, card, run, reason)

    def _drop_record(
        self,
        record: Path,
        reason: str,
        where: tuple[str | None, str | None, str | None],
    ) -> None:
        board, card, run = where
        texts = {
            "invalid": "the process record cannot name the command; dropped",
            "no-match": "the process record names a group the command cannot have "
            "started; left alone, and the record dropped",
        }
        self.s.log.emit(
            "command.record-dropped",
            texts[reason],
            board=board,
            card=card,
            run=run,
            reason=reason,
        )
        with contextlib.suppress(OSError):
            record.unlink()

    async def _end_record(
        self, record: Path, board: str, card: str, run: str, reason: str
    ) -> None:
        """End the group a record names when it is the command's; remove the record."""
        try:
            found = await self.s.adapter.leftover(record)
        except InvalidRecord:
            self._drop_record(record, "invalid", (board, card, run))
            return
        if found.pgid is not None:
            await self._end_group(board, card, run, reason, found.pgid)
        elif found.no_match:
            self._drop_record(record, "no-match", (board, card, run))
            return
        with contextlib.suppress(OSError):
            record.unlink()

    async def clear_records(self, only: set[str] | None = None) -> None:
        """Records left from an earlier life, read before the start-up sweep.

        A record whose run is open and its own is left to the sweep's lost-run
        rule. For any other (ended, another claimer's, its card, board or run gone)
        the recorded command is ended when it matches, and the record removed. A
        run that cannot be read for passing trouble keeps its record for the next
        sweep. The file name is never parsed: the record names its run.
        """
        folder = self.s.settings.state_dir / "processes"
        try:
            names = sorted(os.listdir(folder))
        except OSError:
            return
        for name in names:
            if only is not None and name not in only:
                continue
            path = folder / name
            try:
                named = self.s.adapter.record_run(path)
            except InvalidRecord:
                self._drop_record(path, "invalid", (None, None, None))
                continue
            if named is None:
                continue
            board, card, run = named
            held = self.held.get((board, card))
            if held is not None and held.run_id == run:
                continue
            try:
                found = await self.s.api.run(board, card, run)
            except Transient as error:
                self.s.request_failed(error, None, board=board, card=card, run=run)
                self.pending_records.add(name)
                continue
            except Refused:
                found = None  # any refusal: the run counts as gone
            self.pending_records.discard(name)
            mine = found is not None and found.claimed_by == self.s.settings.actor
            if found is not None and found.open and mine:
                continue  # the lost-run rule ends it, then reports the run
            await self._end_record(path, board, card, run, "restarted")

    async def _end_group(
        self, board: str, card: str, run: str, reason: str, pgid: int
    ) -> None:
        where: Where = {"board": board, "card": card, "run": run}
        self.s.log.emit(
            "command.stopping",
            "ending the command an earlier dispatcher left running",
            reason=reason,
            pid=pgid,
            **where,
        )
        if await self.s.adapter.end_leftover(pgid, self.s.settings.timing.kill_grace):
            self.s.log.emit(
                "command.killed", "the command's process group was killed", **where
            )

    def _spawn_work(self, work: Coroutine[Any, Any, Any]) -> asyncio.Task[Any]:
        task = self._guarded(work)
        self.work_tasks.add(task)
        task.add_done_callback(self.work_tasks.discard)
        return task

    async def _read_workflow(
        self, board: str, *, failing: bool = False
    ) -> Workflow | None:
        try:
            workflow = await self.s.api.workflow(board)
        except Transient as error:
            self.s.request_failed(error, None, board=board)
            if failing:
                raise
            return None
        except Refused as refused:
            if refused.status == 404:
                self._board_missing(board)
                return None
            # Refused, not passing trouble: logged, and the board waits for the
            # next sweep.
            self.s.request_failed(refused, None, board=board)
            return None
        self.workflows[board] = workflow
        return workflow

    async def _served_workflow(
        self, board: str, *, failing: bool = False
    ) -> Workflow | None:
        """The board's workflow, fresh, when its actor is listed as a dispatcher."""
        workflow = await self._read_workflow(board, failing=failing)
        if workflow is None:
            return None
        if self.s.settings.actor not in workflow.dispatchers:
            if self.s.log.once(("not-dispatcher", board, workflow.fingerprint)):
                self.s.log.emit(
                    "board.skipped",
                    f"{self.s.settings.actor} is not a dispatcher of this board",
                    board=board,
                    reason="not-dispatcher",
                )
            return None
        return workflow

    # -- acting on a board ---------------------------------------------------

    def _view(self) -> View:
        return View(
            actor=self.s.settings.actor,
            profiles=self.s.settings.profiles,
            held=self.held,
            claiming=self.claiming,
            attempted=self.attempted,
            caught_up=self.caught_up,
            given_up=self.given_up,
            stopping=self.s.stop.stopping,
        )

    def _slots(self) -> Slots:
        settings = self.s.settings
        slots = Slots(
            settings.max_runs,
            {name: profile.max_parallel for name, profile in settings.profiles.items()},
        )
        for profile in self.reserved.values():
            slots.take(profile)
        return slots

    def _schedule_actions(
        self, board: str, workflow: Workflow, cards: list[Card], only: str | None = None
    ) -> list[asyncio.Task[bool]]:
        skills_dir = self.s.settings.skills_dir
        actions = plan_board(
            board,
            workflow,
            cards,
            self._view(),
            self._slots(),
            lambda name: read_skill(skills_dir, name),
            only=only,
        )
        claim_tasks: list[asyncio.Task[bool]] = []
        for action in actions:
            if isinstance(action, Skip):
                self._log_skip(board, action.card, action.lane, action.reason)
            elif isinstance(action, CatchUp):
                self._catch_up(board, action.card)
            elif isinstance(action, Claim):
                if self.s.stop.stopping or board in self.dropped:
                    break
                lane = action.lane
                assert lane.runner is not None
                key = (board, action.card.id)
                visit = (board, action.card.id, action.card.lane_revision)
                if key in self.held or key in self.claiming or visit in self.attempted:
                    continue
                if not self._slots().free(lane.runner):
                    self._log_skip(board, action.card, lane, "no-slot")
                    continue
                claim_tasks.append(
                    self._start_claim(
                        board,
                        action.card,
                        lane.slug,
                        lane.runner,
                        lane.skill,
                        action.skill,
                    )
                )
        return claim_tasks

    async def _await_claims(self, tasks: list[asyncio.Task[bool]]) -> int:
        if not tasks:
            return 0
        results = await asyncio.gather(*(asyncio.shield(task) for task in tasks))
        return sum(1 for result in results if result)

    async def _act(
        self, board: str, workflow: Workflow, cards: list[Card], only: str | None = None
    ) -> int:
        tasks = self._schedule_actions(board, workflow, cards, only=only)
        return await self._await_claims(tasks)

    def _log_skip(self, board: str, card: Card, lane: Lane, reason: str) -> None:
        if not self.s.log.once(
            ("card.skipped", board, card.id, card.lane_revision, reason)
        ):
            return
        self.s.log.emit(
            "card.skipped",
            f"not claimed ({reason})",
            board=board,
            card=card.id,
            run=None if card.run is None else card.run.id,
            lane=lane.slug,
            lane_revision=card.lane_revision,
            runner=lane.runner,
            skill=lane.skill,
            reason=reason,
        )

    def _catch_up(self, board: str, card: Card) -> None:
        assert card.run is not None
        self.caught_up.add((board, card.id, card.run.id))
        self._spawn_work(
            self._catch_up_move(board, card.id, card.run.id, card.lane_revision)
        )

    async def _catch_up_move(
        self, board: str, card: str, run_id: str, revision: int
    ) -> None:
        api = self.s.api
        try:
            run = await self.s.read(
                lambda: api.run(board, card, run_id),
                board=board,
                card=card,
                run=run_id,
                once=("catch-up", board, card, run_id),  # logged once per run
            )
        except ReadRefused:
            self.caught_up.discard((board, card, run_id))  # the next sweep tries again
            return
        if run is None or board in self.dropped:
            return
        ended: Ended = ended_from_run(run, lane_revision=revision)
        log_run_ended(self.s, ended)
        await outcome_move(self.s, ended, lambda: board in self.dropped)

    # -- claims --------------------------------------------------------------

    def _start_claim(
        self,
        board: str,
        card: Card,
        lane: str,
        runner: str,
        skill_name: str | None,
        skill: bytes,
    ) -> asyncio.Task[bool]:
        key = (board, card.id)
        self.attempted.add((board, card.id, card.lane_revision))
        self.claiming.add(key)
        self.reserved[key] = runner
        return self._spawn_work(
            self._claim_request(board, card, lane, runner, skill_name, skill)
        )

    async def _claim(
        self,
        board: str,
        card: Card,
        lane: str,
        runner: str,
        skill_name: str | None,
        skill: bytes,
    ) -> bool:
        task = self._start_claim(board, card, lane, runner, skill_name, skill)
        result: bool = await asyncio.shield(task)
        return result

    async def _claim_request(
        self,
        board: str,
        card: Card,
        lane: str,
        runner: str,
        skill_name: str | None,
        skill: bytes,
    ) -> bool:
        key = (board, card.id)
        held: HeldRun | None = None
        handed_off = False
        try:
            async with self._claim_sem:
                if self.s.stop.stopping or board in self.dropped:
                    self.attempted.discard((board, card.id, card.lane_revision))
                    return False
                claimed = await self._send_claim(board, card, lane, runner)
            if claimed is None:
                return False
            self.given_up.discard((board, card.id, card.lane_revision))
            run, adopted = claimed
            profile = self.s.settings.profiles[runner]
            held = HeldRun(self.s, profile, skill_name, skill, run, self._held_done)
            self._seq += 1
            self._held_seq[(board, card.id, run.id)] = self._seq
            self.held[key] = held
            self.s.log.emit(
                "run.claimed",
                "claimed a run"
                + (" (its earlier claim's answer was lost)" if adopted else ""),
                board=board,
                card=card.id,
                run=run.id,
                lane=run.lane,
                lane_revision=run.lane_revision,
                runner=runner,
                skill=run.skill,
                reporter=profile.reporter,
                adopted=adopted,
            )
            if board in self.dropped:
                held.drop_board()
            task = asyncio.create_task(held.life())
            self.held_tasks.add(task)
            task.add_done_callback(self.held_tasks.discard)
            handed_off = True
            return True
        finally:
            self.claiming.discard(key)
            if not handed_off:
                if held is not None:
                    if self.held.get(key) is held:
                        del self.held[key]
                    self._held_seq.pop((board, card.id, held.run_id), None)
                self.reserved.pop(key, None)

    async def _send_claim(
        self, board: str, card: Card, lane: str, runner: str
    ) -> tuple[Run, bool] | None:
        """Send the claim, once more after no answer; the run and whether adopted."""
        api = self.s.api
        settings = self.s.settings
        reporter = settings.profiles[runner].reporter
        where = {"board": board, "card": card.id}
        visit = (board, card.id, card.lane_revision)
        for attempt in (1, 2):
            try:
                run = await api.claim(
                    board, card.id, settings.actor, card.lane_revision, reporter
                )
                return run, False
            except Transient as error:
                if attempt == 1:
                    self.s.request_failed(error, settings.timing.retry_initial, **where)
                    await asyncio.sleep(settings.timing.retry_initial)
                    if self.s.stop.stopping or board in self.dropped:
                        return None
                    continue
                self.s.request_failed(error, None, **where)
                self._give_up(board, card, lane)
                return None
            except Refused as error:
                may_adopt = attempt == 2 or visit in self.given_up
                own = self._own_claimed_run(error) if may_adopt else None
                if own is not None:
                    adopted = await self._adopt(board, card.id, own)
                    return None if adopted is None else (adopted, True)
                self._claim_refused(board, card, lane, error)
                return None
        return None

    def _give_up(self, board: str, card: Card, lane: str) -> None:
        """A claim without an answer twice: a later sweep may send it again."""
        visit = (board, card.id, card.lane_revision)
        self.attempted.discard(visit)
        self.given_up.add(visit)
        if self.s.log.once(("claim.given-up", *visit)):
            self.s.log.emit(
                "claim.given-up",
                "the claim got no answer twice; a later sweep tries again",
                board=board,
                card=card.id,
                lane=lane,
                lane_revision=card.lane_revision,
            )

    async def _adopt(self, board: str, card: str, run_id: str) -> Run | None:
        """Read its own claimed run whose claim answer was lost."""
        api = self.s.api
        try:
            return await self.s.read(
                lambda: api.run(board, card, run_id), board=board, card=card, run=run_id
            )
        except ReadRefused:
            return None

    def _own_claimed_run(self, error: Refused) -> str | None:
        if error.status != 409 or error.reason != "run-exists":
            return None
        try:
            run = parse_run_summary(error.body.get("run"))
        except ValueError:
            return None
        mine = run.claimed_by == self.s.settings.actor
        if mine and run.state == "claimed" and run.started is None:
            return run.id
        return None

    def _claim_refused(self, board: str, card: Card, lane: str, error: Refused) -> None:
        if error.reason == "blocked":
            self.attempted.discard((board, card.id, card.lane_revision))
        once_key = (
            "claim.refused",
            board,
            card.id,
            card.lane_revision,
            error.status,
            error.reason,
        )
        if not self.s.log.once(once_key):
            return
        self.s.log.emit(
            "claim.refused",
            f"the claim was refused with {error.status}"
            + (f" ({error.reason})" if error.reason else ""),
            level="info" if error.status == 409 else "warn",
            board=board,
            card=card.id,
            lane=lane,
            lane_revision=card.lane_revision,
            status=error.status,
            reason=error.reason,
        )

    def _held_done(self, held: HeldRun) -> None:
        key = (held.board, held.card)
        if not held.settled:
            self._unreported += 1
            self.s.log.emit(
                "run.unreported",
                "the run could not be reported",
                board=held.board,
                card=held.card,
                run=held.run_id,
            )
        if self.held.get(key) is held:
            del self.held[key]
        self._held_seq.pop((held.board, held.card, held.run_id), None)
        self.reserved.pop(key, None)
        self.caught_up.add((held.board, held.card, held.run_id))
        # Never reported again in this life, the lost-run rule included: its report
        # was made, or refused (403, 404) and is not sent again.
        self.lost_reported.add((held.board, held.card, held.run_id))
        self.request_sweep("slot-free")
