"""The life of one run the dispatcher holds: prepare, start, watch, report, move."""

import asyncio
import contextlib
import time
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from kaban_dispatcher.activity import ActivityTracker
from kaban_dispatcher.adapters.base import (
    CleanupHandle,
    ExitInfo,
    Handle,
    RunContext,
    StartFailed,
)
from kaban_dispatcher.config import Profile
from kaban_dispatcher.errors import ReadRefused, Refused, TokenRefused, Transient
from kaban_dispatcher.model import Run
from kaban_dispatcher.outcomes import ended_from_run, log_run_ended, outcome_move
from kaban_dispatcher.rundir import create_run_dir, process_record_path, run_dir_path
from kaban_dispatcher.services import Services, Where

NOTE_PREFIX = "kaban-dispatcher: "


@dataclass(frozen=True)
class Cause:
    """Why the dispatcher reports a run `failed`: the log's reason and the note."""

    reason: str
    note: str


def seconds_text(value: float) -> str:
    return str(int(value)) if float(value).is_integer() else str(value)


def cause_of_exit(info: ExitInfo) -> Cause:
    if info.signal is not None:
        return Cause(
            "signal",
            f"{NOTE_PREFIX}the command was ended by signal {info.signal} "
            "without reporting an outcome.",
        )
    return Cause(
        "no-outcome",
        f"{NOTE_PREFIX}the command ended with exit status {info.exit_status} "
        "without reporting an outcome.",
    )


def cause_timeout(timeout: float) -> Cause:
    return Cause(
        "timeout",
        f"{NOTE_PREFIX}the command ran past its time limit of "
        f"{seconds_text(timeout)} seconds and was stopped.",
    )


def cause_start_failed(reason: str) -> Cause:
    return Cause(
        "start-failed", f"{NOTE_PREFIX}the command could not be started ({reason})."
    )


STOPPED = Cause(
    "stopped", f"{NOTE_PREFIX}the dispatcher stopped while the command was running."
)
RESTARTED = Cause(
    "restarted",
    f"{NOTE_PREFIX}the dispatcher restarted; this run's command is no longer watched.",
)
LOST = Cause("lost", f"{NOTE_PREFIX}the dispatcher lost track of this run.")


def cause_read_refused(status: int | None) -> Cause:
    return Cause(
        "read-refused",
        f"{NOTE_PREFIX}the server refused a read this run needed (status {status}).",
    )


INTERNAL = Cause(
    "internal-error",
    f"{NOTE_PREFIX}the dispatcher had an internal error while handling this run.",
)


@dataclass(frozen=True)
class OutcomeReport:
    """An outcome the dispatcher should submit if the run is still open."""

    state: str
    reason: str
    note: str | None
    cost_usd: float | None = None
    question: str | None = None


def _from_cause(cause: Cause, *, cost_usd: float | None = None) -> OutcomeReport:
    return OutcomeReport(
        state="failed", reason=cause.reason, note=cause.note, cost_usd=cost_usd
    )


async def report_outcome(
    services: Services,
    board: str,
    card: str,
    run_id: str,
    state: str,
    reason: str,
    note: str | None,
    *,
    read_first: bool,
    cost_usd: float | None = None,
    question: str | None = None,
) -> Run | None:
    """Report an open run's outcome, or take the outcome it already has.

    Returns the run once it has ended, or None when it cannot be reported (a refusal
    other than `run-ended`, or a board or card that is gone).
    """
    api = services.api
    actor = services.settings.actor
    where: Where = {"board": board, "card": card, "run": run_id}
    need_read = read_first
    while True:
        if need_read:
            run = await services.read(lambda: api.run(board, card, run_id), **where)
            if run is None:
                return None  # 404: the board or card is gone
            if not run.open:
                return run
        try:
            reported = await services.retry(
                lambda: api.report(
                    board,
                    card,
                    run_id,
                    actor,
                    state,
                    note,
                    cost_usd=cost_usd,
                    question=question,
                ),
                **where,
            )
        except Refused as error:
            services.log.emit(
                "report.refused",
                f"the {state} report was refused with {error.status}",
                level="info" if error.reason == "run-ended" else "warn",
                status=error.status,
                reason=error.reason,
                **where,
            )
            if error.reason != "run-ended":
                return None
            need_read = True
            continue
        services.log.emit(
            "run.reported",
            f"reported the run {state} ({reason})",
            state=state,
            reason=reason,
            **where,
        )
        return reported


async def report_failed(
    services: Services,
    board: str,
    card: str,
    run_id: str,
    cause: Cause,
    *,
    read_first: bool,
) -> Run | None:
    """Report an open run `failed`, or take the outcome it already has."""
    return await report_outcome(
        services,
        board,
        card,
        run_id,
        "failed",
        cause.reason,
        cause.note,
        read_first=read_first,
    )


async def first_of(*waits: asyncio.Future[Any], timeout: float | None) -> None:
    """Wait until one of the futures is done or the time is up."""
    await asyncio.wait(waits, timeout=timeout, return_when=asyncio.FIRST_COMPLETED)


class HeldRun:
    def __init__(
        self,
        services: Services,
        profile: Profile,
        skill_name: str | None,
        skill_text: bytes,
        run: Run,
        on_done: Callable[[HeldRun], None],
    ) -> None:
        self.services = services
        self.profile = profile
        self.skill_name = skill_name
        self.skill_text = skill_text
        self.run = run
        self.board = run.board
        self.card = run.card
        self.run_id = run.id
        self.lane = run.lane
        self.ended = asyncio.Event()
        self.board_gone = False
        self.settled = False
        self.handle: Handle | None = None
        self.last_state: str | None = None
        self.started_mono: float = time.monotonic()
        self.started_wall: float = time.time()
        self.run_dir: Path | None = None
        self.duration_seconds: float | None = None
        self._confirmed_ended = False
        self._final_state: str | None = None
        self._cleaned_up = False
        self._on_done = on_done

    @property
    def final_state(self) -> str | None:
        return self._final_state

    @property
    def activity(self) -> ActivityTracker | None:
        tracker = getattr(self.handle, "activity", None)
        return tracker if isinstance(tracker, ActivityTracker) else None

    @property
    def output_log(self) -> Path | None:
        path = getattr(self.handle, "output_log", None)
        if isinstance(path, Path):
            return path
        return self.run_dir / "output.log" if self.run_dir is not None else None

    @property
    def worktree_path(self) -> Path | None:
        path = getattr(self.handle, "worktree_path", None)
        return path if isinstance(path, Path) else None

    def mark_ended(self, state: str | None = None, *, confirmed: bool = False) -> None:
        """The run has ended (reported, cleared, or the card moved away)."""
        if state is not None:
            self.last_state = state
            self._confirmed_ended = True
        elif confirmed:
            self._confirmed_ended = True
        self.ended.set()

    def drop_board(self) -> None:
        self.board_gone = True
        self.ended.set()

    def _where(self) -> dict[str, str]:
        return {"board": self.board, "card": self.card, "run": self.run_id}

    async def _cleanup_handle(self, final_state: str | None) -> None:
        """Run optional handle cleanup once after the process has exited."""
        if self._cleaned_up:
            return
        handle = self.handle
        if handle is None or handle.alive():
            return
        self._cleaned_up = True
        if isinstance(handle, CleanupHandle):
            try:
                await handle.cleanup(final_state)
            except Exception as error:
                self.services.log.emit(
                    "run.internal-error",
                    "internal error while cleaning up the run",
                    error_type=type(error).__name__,
                    error=str(error),
                    **self._where(),
                )

    async def life(self) -> None:
        try:
            await self._life()
        except TokenRefused:
            pass
        except ReadRefused as refused:  # logged as request.failed already
            await self._give_up(cause_read_refused(refused.status), read_first=False)
        except Exception as error:  # any unexpected error ends the run, not the program
            self.services.log.emit(
                "run.internal-error",
                "internal error while handling the run",
                error_type=type(error).__name__,
                error=str(error),
                **self._where(),
            )
            await self._give_up(INTERNAL, read_first=True)
        finally:
            try:
                await self._cleanup_handle(self._final_state)
            finally:
                self._forget_record()
                self._on_done(self)

    def record_path(self) -> Path:
        state_dir = self.services.settings.state_dir
        return process_record_path(state_dir, self.board, self.card, self.run_id)

    def _forget_record(self) -> None:
        """The run's handling ends: its process record goes, unless it still runs."""
        if self.handle is not None and self.handle.alive():
            return  # a stop deadline passed: the next start may still end it
        with contextlib.suppress(OSError):
            self.record_path().unlink()

    async def _give_up(self, cause: Cause, *, read_first: bool) -> None:
        """End the command as for a stop, and report the run `failed`."""
        services = self.services
        try:
            handle = self.handle
            if handle is not None and handle.alive():
                services.log.emit(
                    "command.stopping",
                    "ending the command, as on a stop",
                    reason="dispatcher-stopping",
                    pid=handle.pid,
                    **self._where(),
                )
                exit_task = asyncio.ensure_future(handle.wait())
                try:
                    await self._end(handle, exit_task)
                finally:
                    if not exit_task.done():
                        exit_task.cancel()
                    await asyncio.gather(exit_task, return_exceptions=True)
            if self.board_gone:
                self.settled = True
                self._final_state = self.last_state
                return
            try:
                final = await report_failed(
                    services,
                    self.board,
                    self.card,
                    self.run_id,
                    cause,
                    read_first=read_first,
                )
            except ReadRefused:
                final = None
            self.settled = True
            self._final_state = final.state if final is not None else self.last_state
            await self._cleanup_handle(self._final_state)
            if final is not None:
                ended = ended_from_run(final)
                log_run_ended(services, ended)
                await outcome_move(services, ended, lambda: self.board_gone)
        except TokenRefused:
            pass
        except Exception as again:
            services.log.emit(
                "run.internal-error",
                "internal error while ending the run",
                error_type=type(again).__name__,
                error=str(again),
                **self._where(),
            )

    async def _life(self) -> None:
        services = self.services
        report: OutcomeReport | None = None
        card_json = await self._read_card()
        if card_json is None:
            self.board_gone = True
        run_dir = run_dir_path(
            services.settings.state_dir,
            self.board,
            self.card,
            self.run_id,
            self.run.claimed,
        )
        self.run_dir = run_dir
        if card_json is not None and not services.stop.stopping:
            try:
                create_run_dir(
                    services.settings.state_dir,
                    run_dir,
                    self.run.raw,
                    card_json,
                    self.skill_text,
                )
            except OSError as error:
                reason = error.strerror or str(error)
                report = _from_cause(cause_start_failed(reason[:200]))
                services.log.emit(
                    "command.start-failed",
                    f"the run folder could not be written ({reason[:200]})",
                    **self._where(),
                )
            else:
                report = await self._start_and_watch(card_json, run_dir)
        elif card_json is not None:
            report = _from_cause(STOPPED)
        if self.board_gone:
            self.settled = True
            self._final_state = self.last_state
            services.log.emit(
                "move.skipped",
                "the board was deleted; no report and no move",
                outcome=self.last_state,
                reason="board-deleted",
                **self._where(),
            )
            return
        if report is None:
            final = await services.read(
                lambda: services.api.run(self.board, self.card, self.run_id),
                **self._where(),
            )
            self.settled = True
            if final is None or final.open:
                self._final_state = self.last_state
                return
        else:
            final = await report_outcome(
                services,
                self.board,
                self.card,
                self.run_id,
                report.state,
                report.reason,
                report.note,
                read_first=True,
                cost_usd=report.cost_usd,
                question=report.question,
            )
            self.settled = True  # a refused report was logged; it is not retried
            if final is None:
                self._final_state = self.last_state
                return
        self._final_state = final.state
        await self._cleanup_handle(self._final_state)
        ended = ended_from_run(final)
        log_run_ended(services, ended)
        await outcome_move(services, ended, lambda: self.board_gone)

    async def _read_card(self) -> dict[str, Any] | None:
        api = self.services.api
        # None for a 404: the board (or its card) is gone.
        return await self.services.read(
            lambda: api.card(self.board, self.card), **self._where()
        )

    async def _start_and_watch(
        self, card_json: dict[str, Any], run_dir: Any
    ) -> OutcomeReport | None:
        services = self.services
        if not self.profile.enforces_outside_text:
            question = (
                f"Card contains outside text and harness '{self.profile.adapter}' "
                "cannot enforce the tight outside-text tool allowlist; "
                "review or configure Claude/Pi."
            )
            return OutcomeReport(
                state="needs-input",
                reason="outside-text-unenforced",
                note=f"{NOTE_PREFIX}{question}",
                question=question,
            )
        ctx = RunContext(
            board=self.board,
            card=self.card,
            run=self.run_id,
            lane=self.lane,
            lane_revision=self.run.lane_revision,
            profile=self.profile,
            skill_name=self.skill_name,
            skill_text=self.skill_text,
            card_json=card_json,
            run_json=self.run.raw,
            run_dir=run_dir,
            server_url=services.settings.server.base_url,
            reporter_token=services.secrets.reporter_tokens.get(self.profile.name),
            process_record=self.record_path(),
            max_seconds=self.profile.timeout + services.settings.timing.kill_grace,
            state_dir=services.settings.state_dir,
        )
        try:
            handle = await services.adapter.start(ctx)
        except StartFailed as error:
            services.log.emit(
                "command.start-failed",
                f"the command could not be started ({error.reason})",
                **self._where(),
            )
            return _from_cause(cause_start_failed(error.reason))
        self.handle = handle
        tracker = self.activity
        self.started_mono = (
            tracker.started_mono if tracker is not None else time.monotonic()
        )
        self.started_wall = time.time()
        running = asyncio.create_task(self._mark_running())
        try:
            why, info = await self._watch(handle)
        except BaseException:
            if not running.done():
                running.cancel()
            await asyncio.gather(running, return_exceptions=True)
            raise
        self.duration_seconds = info.seconds
        if not running.done():
            await first_of(running, timeout=services.settings.timing.request_timeout)
            if not running.done():
                running.cancel()
        await asyncio.gather(running, return_exceptions=True)
        if not running.cancelled():
            running.result()
        if why == "dispatcher-stopping":
            return _from_cause(STOPPED)
        if why == "timeout":
            return _from_cause(cause_timeout(self.profile.timeout))
        if why == "run-ended":
            return None
        if info.reported_state is not None:
            return OutcomeReport(
                state=info.reported_state,
                reason="adapter-result",
                note=info.reported_note,
                cost_usd=info.cost_usd,
            )
        return _from_cause(cause_of_exit(info), cost_usd=info.cost_usd)

    async def _mark_running(self) -> None:
        services = self.services
        backoff = services.backoff()
        api = services.api
        while not self.ended.is_set():
            try:
                await api.report(
                    self.board,
                    self.card,
                    self.run_id,
                    services.settings.actor,
                    "running",
                    None,
                )
            except Transient as error:
                delay = backoff.next()
                services.request_failed(error, delay, **self._where())
                await asyncio.sleep(delay)
                continue
            except Refused as error:
                if error.reason == "run-ended":
                    self.mark_ended(confirmed=True)
                else:
                    services.log.emit(
                        "report.refused",
                        f"the running report was refused with {error.status}",
                        level="warn",
                        status=error.status,
                        reason=error.reason,
                        **self._where(),
                    )
                return
            except TokenRefused:
                return
            services.log.emit("run.running", "the run is running", **self._where())
            return

    async def _is_still_open(
        self,
        exit_task: asyncio.Future[ExitInfo],
        stop_wait: asyncio.Future[Any],
        timeout: float,
    ) -> bool:
        """Verify with the server when an end signal carried no terminal state."""
        if self.board_gone or self._confirmed_ended:
            return False
        run_check = asyncio.ensure_future(
            self.services.api.run(self.board, self.card, self.run_id)
        )
        try:
            await first_of(run_check, exit_task, stop_wait, timeout=timeout)
            if not run_check.done():
                return False
            try:
                run = run_check.result()
            except TokenRefused:
                raise
            except Refused, Transient:
                return False
        finally:
            if not run_check.done():
                run_check.cancel()
            await asyncio.gather(run_check, return_exceptions=True)
        if self.board_gone or self._confirmed_ended:
            return False
        return run.open

    async def _watch(self, handle: Handle) -> tuple[str | None, ExitInfo]:
        """Wait for the command's end; end it on time limit, run end or stop."""
        services = self.services
        timing = services.settings.timing
        stop = services.stop.event
        exit_task = asyncio.ensure_future(handle.wait())
        stop_wait = asyncio.ensure_future(stop.wait())
        ended_wait = asyncio.ensure_future(self.ended.wait())
        deadline = time.monotonic() + self.profile.timeout
        why: str | None = None
        try:
            while not exit_task.done():
                if stop.is_set():
                    why = "dispatcher-stopping"
                    break
                left = deadline - time.monotonic()
                if left <= 0:
                    why = "timeout"
                    break
                if self.ended.is_set():
                    if not self.board_gone and not self._confirmed_ended:
                        self.ended.clear()
                        ended_wait.cancel()
                        await asyncio.gather(ended_wait, return_exceptions=True)
                        ended_wait = asyncio.ensure_future(self.ended.wait())
                        if await self._is_still_open(exit_task, stop_wait, left):
                            continue
                        if exit_task.done():
                            break
                        if stop.is_set():
                            why = "dispatcher-stopping"
                            break
                        left = deadline - time.monotonic()
                        if left <= 0:
                            why = "timeout"
                            break
                        self._confirmed_ended = True
                        self.ended.set()
                    grace = min(timing.exit_grace, left)
                    await first_of(exit_task, stop_wait, timeout=grace)
                    if exit_task.done():
                        break
                    if stop.is_set():
                        why = "dispatcher-stopping"
                    elif timing.exit_grace >= left:
                        why = "timeout"
                    else:
                        why = "run-ended"
                    break
                await first_of(exit_task, stop_wait, ended_wait, timeout=left)
            if why is not None:
                services.log.emit(
                    "command.stopping",
                    f"ending the command ({why})",
                    reason=why,
                    pid=handle.pid,
                    **self._where(),
                )
                await self._end(handle, exit_task)
            info = await exit_task
            if why is None and handle.alive():
                services.log.emit(
                    "command.group-ended",
                    "the command exited; ending the processes left in its group",
                    pid=handle.pid,
                    **self._where(),
                )
                await self._end(handle, exit_task)
        finally:
            stop_wait.cancel()
            ended_wait.cancel()
            if not exit_task.done():
                exit_task.cancel()
            await asyncio.gather(
                stop_wait, ended_wait, exit_task, return_exceptions=True
            )
        services.log.emit(
            "command.ended",
            "the command ended",
            exit_status=info.exit_status,
            signal=info.signal,
            seconds=info.seconds,
            **self._where(),
        )
        return why, info

    async def _end(self, handle: Handle, exit_task: asyncio.Future[ExitInfo]) -> None:
        """The polite signal to the group, then a kill if any process is left."""
        services = self.services
        await handle.terminate()
        deadline = time.monotonic() + services.settings.timing.kill_grace
        while handle.alive() and time.monotonic() < deadline:
            if services.stop.kill_now.is_set():
                break
            await asyncio.sleep(0.05)
        if handle.alive():
            await handle.kill()
            services.log.emit(
                "command.killed",
                "the command's process group was killed",
                **self._where(),
            )
        await exit_task
