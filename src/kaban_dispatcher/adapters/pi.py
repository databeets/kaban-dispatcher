"""Headless Pi adapter: live NDJSON streaming, USD cost, and git worktrees."""

import asyncio
import json
import math
import os
import shutil
import signal
import threading
from collections import deque
from collections.abc import Mapping
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any

from kaban_dispatcher.activity import ActivityTracker
from kaban_dispatcher.adapters.base import ExitInfo, Leftover, RunContext, StartFailed
from kaban_dispatcher.adapters.claude import (
    append_worktree_summary,
    build_prompt,
    build_system_prompt,
    sanitize_note,
)
from kaban_dispatcher.adapters.command import (
    command_env,
    placeholder_values,
    program_path,
)
from kaban_dispatcher.config import ConfigError, Profile, fill_placeholders
from kaban_dispatcher.log import Log
from kaban_dispatcher.process import (
    Process,
    Record,
    end_group,
    group_alive,
    group_start_times,
    read_record,
    start_time,
    write_record,
)
from kaban_dispatcher.tokens import hide_tokens
from kaban_dispatcher.worktree import (
    WorktreeInfo,
    WorktreeManager,
    is_git_repo,
    resolve_repo,
)

_MIN_STDOUT_CAPTURE = 4 * 1024 * 1024
_MAX_STDOUT_CAPTURE = 64 * 1024 * 1024
_MAX_COST_USD = 100_000.0
_MAX_NOTE_CHARS = 4000
_MAX_TEXT_BUFFER_CHARS = 32_768
_PI_EVENT_TYPES = frozenset(
    {
        "session",
        "agent_start",
        "agent_end",
        "agent_settled",
        "turn_start",
        "turn_end",
        "message_start",
        "message_update",
        "message_end",
        "tool_execution_start",
        "tool_execution_update",
        "tool_execution_end",
        "compaction_start",
        "compaction_end",
        "auto_compaction_start",
        "auto_compaction_end",
        "auto_retry_start",
        "auto_retry_end",
    }
)
_FAILED_STOP_REASONS = frozenset({"error", "aborted", "length"})


@dataclass(frozen=True)
class PiSummary:
    """Aggregated state captured from a `pi --mode json` NDJSON stream."""

    saw_event: bool
    final_text: str
    total_cost_usd: float | None
    last_stop_reason: str | None
    error_message: str
    settled_aborted: bool
    retry_failed: bool
    turn_count: int


def _tool_label(obj: Mapping[str, Any]) -> str:
    tool_name = obj.get("toolName")
    if isinstance(tool_name, str) and tool_name.strip():
        return tool_name.strip()
    return "tool"


def _extract_assistant_cost(message: Mapping[str, Any]) -> float | None:
    usage = message.get("usage")
    if not isinstance(usage, Mapping):
        return None
    cost = usage.get("cost")
    if not isinstance(cost, Mapping):
        return None
    raw_total = cost.get("total")
    if isinstance(raw_total, (int, float)) and not isinstance(raw_total, bool):
        val = float(raw_total)
        if math.isfinite(val) and 0.0 <= val <= _MAX_COST_USD:
            return val
    return None


def _extract_assistant_texts(message: Mapping[str, Any]) -> list[str]:
    content = message.get("content")
    texts: list[str] = []
    if isinstance(content, list):
        for part in content:
            if isinstance(part, Mapping) and part.get("type") == "text":
                raw_text = part.get("text")
                if isinstance(raw_text, str) and raw_text.strip():
                    texts.append(raw_text.strip())
    elif isinstance(content, str) and content.strip():
        texts.append(content.strip())
    return texts


class _PiCapture:
    """Thread-safe accumulator for live `pi --mode json` NDJSON stdout."""

    def __init__(self, activity: ActivityTracker | None = None) -> None:
        self._lock = threading.Lock()
        self._activity = activity
        self._saw_event = False
        self._turn_num = 0
        self._text_segments: deque[str] = deque()
        self._text_chars = 0
        self._cost_sum = 0.0
        self._has_cost = False
        self._cost_overflow = False
        self._last_stop_reason: str | None = None
        self._last_error_message = ""
        self._settled_aborted = False
        self._retry_failed = False
        self._retry_error = ""

    def _append_text(self, segment: str) -> None:
        if len(segment) > _MAX_TEXT_BUFFER_CHARS:
            segment = segment[:_MAX_TEXT_BUFFER_CHARS]
        self._text_segments.append(segment)
        self._text_chars += len(segment)
        while (
            len(self._text_segments) > 1 and self._text_chars > _MAX_TEXT_BUFFER_CHARS
        ):
            dropped = self._text_segments.popleft()
            self._text_chars -= len(dropped)

    def feed(self, line: bytes) -> None:
        stripped = line.strip()
        if not stripped.startswith(b"{"):
            return
        try:
            obj = json.loads(stripped)
        except ValueError:
            return
        if not isinstance(obj, dict):
            return
        event_type = obj.get("type")
        if not isinstance(event_type, str) or event_type not in _PI_EVENT_TYPES:
            return

        step_update: tuple[int, str] | None = None

        with self._lock:
            self._saw_event = True
            if event_type == "turn_start":
                self._turn_num += 1
                step_update = (self._turn_num, f"Step {self._turn_num} · thinking")
            elif event_type == "tool_execution_start":
                effective_step = self._turn_num if self._turn_num > 0 else 1
                label = _tool_label(obj)
                step_update = (effective_step, f"Step {effective_step} · {label}")
            elif event_type in ("compaction_start", "auto_compaction_start"):
                if self._turn_num > 0:
                    step_update = (
                        self._turn_num,
                        f"Step {self._turn_num} · compacting",
                    )
                else:
                    step_update = (0, "compacting")
            elif event_type == "auto_retry_start":
                if self._turn_num > 0:
                    step_update = (self._turn_num, f"Step {self._turn_num} · retry")
                else:
                    step_update = (0, "retry")
            elif event_type == "message_end":
                message = obj.get("message")
                if isinstance(message, Mapping) and message.get("role") == "assistant":
                    cost = _extract_assistant_cost(message)
                    if cost is not None:
                        next_total = self._cost_sum + cost
                        if math.isfinite(next_total) and next_total <= _MAX_COST_USD:
                            self._cost_sum = next_total
                            self._has_cost = True
                        else:
                            self._cost_overflow = True

                    for segment in _extract_assistant_texts(message):
                        self._append_text(segment)

                    stop_reason = message.get("stopReason")
                    self._last_stop_reason = (
                        stop_reason.strip()
                        if isinstance(stop_reason, str) and stop_reason.strip()
                        else None
                    )
                    error_msg = message.get("errorMessage")
                    if isinstance(error_msg, str) and error_msg.strip():
                        self._last_error_message = error_msg.strip()
                    elif self._last_stop_reason not in _FAILED_STOP_REASONS:
                        self._last_error_message = ""
                        self._retry_failed = False
                        self._retry_error = ""
            elif event_type == "agent_settled":
                aborted = obj.get("aborted")
                if isinstance(aborted, bool):
                    self._settled_aborted = aborted
            elif event_type == "auto_retry_end":
                success = obj.get("success")
                if success is False:
                    self._retry_failed = True
                    final_error = obj.get("finalError")
                    if isinstance(final_error, str) and final_error.strip():
                        self._retry_error = final_error.strip()
                elif success is True:
                    self._retry_failed = False
                    self._retry_error = ""

        if step_update is not None and self._activity is not None:
            self._activity.record_step(step_update[0], step_update[1])

    def summary(self) -> PiSummary:
        with self._lock:
            segments = deque(self._text_segments)
            total_len = sum(len(s) for s in segments) + 2 * max(0, len(segments) - 1)
            while len(segments) > 1 and total_len > _MAX_NOTE_CHARS:
                dropped = segments.popleft()
                total_len -= len(dropped) + 2
            final_text = "\n\n".join(segments)

            cost_usd: float | None = None
            if (
                self._has_cost
                and not self._cost_overflow
                and math.isfinite(self._cost_sum)
                and 0.0 <= self._cost_sum <= _MAX_COST_USD
            ):
                cost_usd = round(self._cost_sum, 10)

            error_message = (
                self._retry_error
                if self._retry_failed and self._retry_error
                else self._last_error_message
            )

            return PiSummary(
                saw_event=self._saw_event,
                final_text=final_text,
                total_cost_usd=cost_usd,
                last_stop_reason=self._last_stop_reason,
                error_message=error_message,
                settled_aborted=self._settled_aborted,
                retry_failed=self._retry_failed,
                turn_count=self._turn_num,
            )


def _exit_info_from_summary(summary: PiSummary, info: ExitInfo) -> ExitInfo:
    if info.signal is not None or not summary.saw_event:
        return info

    succeeded = (
        info.exit_status == 0
        and not summary.settled_aborted
        and not summary.retry_failed
        and summary.last_stop_reason not in _FAILED_STOP_REASONS
        and not summary.error_message
    )
    if succeeded:
        state = "done"
        note = sanitize_note(summary.final_text, fallback="Completed by pi.")
    else:
        state = "failed"
        if summary.settled_aborted:
            fallback = "Pi run was aborted."
        elif summary.last_stop_reason in _FAILED_STOP_REASONS:
            fallback = f"Pi failed (stopReason {summary.last_stop_reason})."
        elif summary.retry_failed:
            fallback = "Pi failed after retries."
        elif info.exit_status not in (None, 0):
            fallback = f"Pi failed (exit status {info.exit_status})."
        else:
            fallback = "Pi run failed."
        candidate = (
            sanitize_note(summary.error_message, fallback="")
            if summary.error_message
            else ""
        )
        if not candidate and summary.final_text:
            candidate = sanitize_note(summary.final_text, fallback="")
        note = candidate or fallback

    return ExitInfo(
        exit_status=info.exit_status,
        signal=info.signal,
        seconds=info.seconds,
        reported_state=state,
        reported_note=note,
        cost_usd=summary.total_cost_usd,
    )


def parse_pi_output(raw: bytes, info: ExitInfo) -> ExitInfo:
    """Parse `pi --mode json` NDJSON stdout into `ExitInfo`."""
    if info.signal is not None:
        return info
    if not raw.strip():
        return info
    capture = _PiCapture()
    for line in raw.splitlines():
        capture.feed(line)
    return _exit_info_from_summary(capture.summary(), info)


def build_pi_prompt(ctx: RunContext) -> str:
    """Compact user prompt guaranteed not to start with `@`."""
    prompt = build_prompt(ctx)
    if prompt.startswith("@"):
        return f"Kaban card {ctx.card}\n\n{prompt}"
    return prompt


def build_argv(
    ctx: RunContext,
    config_dir: Path,
    worktree: WorktreeInfo | None,
    workdir: Path,
) -> list[str]:
    """Construct the headless `pi --mode json` command line."""
    values = placeholder_values(ctx)
    argv = [fill_placeholders(item, values) for item in ctx.profile.command]
    if "/" in argv[0]:
        argv[0] = os.path.abspath(config_dir / argv[0])
    profile = ctx.profile
    argv.extend(["--mode", "json", "--no-session"])
    if profile.provider is not None:
        argv.extend(["--provider", profile.provider])
    if profile.model is not None:
        argv.extend(["--model", profile.model])
    if profile.effort is not None:
        argv.extend(["--thinking", profile.effort])
    if profile.allowed_tools:
        argv.extend(["--tools", ",".join(profile.allowed_tools)])
    if profile.offline:
        argv.append("--offline")
    if profile.approve or profile.yolo:
        argv.append("--approve")
    argv.extend(
        [
            "--append-system-prompt",
            build_system_prompt(ctx, worktree, workdir),
            "--",
            build_pi_prompt(ctx),
        ]
    )
    return argv


class PiHandle:
    def __init__(
        self,
        process: Process,
        kill_wait: float,
        result_path: Path,
        worktrees: WorktreeManager,
        worktree: WorktreeInfo | None,
        cleanup_policy: str,
        capture: _PiCapture | None = None,
        *,
        activity: ActivityTracker | None = None,
        output_log: Path | None = None,
    ) -> None:
        self._process = process
        self._kill_wait = kill_wait
        self._result_path = result_path
        self._worktrees = worktrees
        self._worktree = worktree
        self._cleanup_policy = cleanup_policy
        self._capture = capture
        self.pid = process.pid
        self.activity = activity
        self.output_log = output_log
        self.worktree_path: Path | None = (
            worktree.worktree if worktree is not None else None
        )

    async def wait(self) -> ExitInfo:
        info = await self._process.wait()
        await self._process.wait_output(self._kill_wait)
        summary = self._capture.summary() if self._capture is not None else None
        if summary is not None and summary.saw_event:
            parsed = _exit_info_from_summary(summary, info)
        else:
            try:
                raw = self._result_path.read_bytes()
            except OSError:
                return info
            parsed = parse_pi_output(raw, info)
        if parsed.reported_state is not None and self._worktree is not None:
            summary_text = await self._worktrees.diff_summary(self._worktree)
            if summary_text is not None:
                parsed = replace(
                    parsed,
                    reported_note=append_worktree_summary(
                        parsed.reported_note or "", summary_text
                    ),
                )
        return parsed

    async def terminate(self) -> None:
        self._process.signal_group(signal.SIGTERM)

    async def kill(self) -> None:
        self._process.signal_group(signal.SIGKILL)

    def alive(self) -> bool:
        return self._process.alive()

    async def cleanup(self, final_state: str | None) -> None:
        if self._worktree is not None:
            await self._worktrees.cleanup(
                self._worktree, final_state, self._cleanup_policy
            )


class PiAdapter:
    def __init__(
        self,
        log: Log,
        config_dir: Path,
        base_env: Mapping[str, str] | None = None,
        worktrees: WorktreeManager | None = None,
    ) -> None:
        self._log = log
        self._config_dir = config_dir
        self._base_env = dict(os.environ if base_env is None else base_env)
        self._worktrees = worktrees if worktrees is not None else WorktreeManager()

    def check(self, profile: Profile) -> list[ConfigError]:
        errors: list[ConfigError] = []
        if program_path(profile, self._config_dir, self._base_env) is None:
            key = f"profiles.{profile.name}.command[0]"
            errors.append(
                ConfigError(
                    key,
                    f"{key}: the program is not found or may not be run by this user",
                )
            )
        if profile.worktree:
            search = profile.env.get("PATH", self._base_env.get("PATH", os.defpath))
            if shutil.which("git", path=search) is None:
                key = f"profiles.{profile.name}.worktree"
                errors.append(
                    ConfigError(
                        key,
                        f"{key}: git is not found on PATH and worktree is enabled",
                    )
                )
        for repo_name, repo_path in profile.repos.items():
            if not is_git_repo(repo_path):
                key = f"profiles.{profile.name}.repos.{repo_name}"
                errors.append(
                    ConfigError(key, f"{key}: {repo_path} is not a git repository")
                )
        return errors

    async def start(self, ctx: RunContext) -> PiHandle:
        repo = resolve_repo(ctx.profile, ctx.card_json)
        worktree: WorktreeInfo | None = None
        if repo is not None and ctx.profile.worktree:
            state_dir = (
                ctx.state_dir if ctx.state_dir is not None else ctx.run_dir.parent
            )
            raw_change = ctx.card_json.get("change")
            change = raw_change if isinstance(raw_change, str) else None
            worktree = await self._worktrees.create(
                repo,
                state_dir,
                ctx.board,
                ctx.card,
                ctx.run,
                ctx.profile.base_branch,
                run_dir=ctx.run_dir,
                change=change,
            )
            workdir = worktree.worktree
        elif repo is not None:
            workdir = repo
        else:
            workdir = ctx.profile.workdir or ctx.run_dir

        argv = build_argv(ctx, self._config_dir, worktree, workdir)
        env = command_env(self._base_env, ctx)
        result_path = ctx.run_dir / "pi-result.jsonl"
        stdout_cap = min(
            max(ctx.profile.output_limit, _MIN_STDOUT_CAPTURE), _MAX_STDOUT_CAPTURE
        )

        def truncated() -> None:
            self._log.emit(
                "output.truncated",
                f"the command's output was cut at {ctx.profile.output_limit} bytes",
                board=ctx.board,
                card=ctx.card,
                run=ctx.run,
                limit=ctx.profile.output_limit,
            )

        def record(pid: int) -> None:
            if ctx.process_record is None:
                return
            started = start_time(pid)
            try:
                if started is None:
                    raise OSError("the process's start time could not be read")
                write_record(
                    ctx.process_record,
                    Record(pid, started, ctx.max_seconds, ctx.board, ctx.card, ctx.run),
                )
            except OSError as error:
                self._log.emit(
                    "command.record-failed",
                    f"the process record {ctx.process_record} could not be written "
                    f"({error.strerror or error})",
                    board=ctx.board,
                    card=ctx.card,
                    run=ctx.run,
                )

        def cancelled(pid: int) -> None:
            self._log.emit(
                "command.start-cancelled",
                f"the start was cancelled; the new process group {pid} was killed",
                board=ctx.board,
                card=ctx.card,
                run=ctx.run,
            )

        activity = ActivityTracker()
        output_log = ctx.run_dir / "output.log"
        capture = _PiCapture(activity=activity)

        try:
            process = await Process.start(
                argv,
                workdir,
                env,
                output_log,
                ctx.profile.output_limit,
                truncated,
                on_started=record,
                on_cancelled=cancelled,
                stdout_file=result_path,
                stdout_limit=stdout_cap,
                on_stdout_line=capture.feed,
                on_activity=activity.record_bytes,
            )
        except OSError as error:
            if worktree is not None:
                await self._worktrees.abort(worktree)
            reason = error.strerror or str(error) or type(error).__name__
            raise StartFailed(hide_tokens(reason)[:200]) from None
        except BaseException:
            if worktree is not None:
                await self._worktrees.abort(worktree)
            raise

        self._log.emit(
            "command.started",
            f"started {argv[0]}",
            board=ctx.board,
            card=ctx.card,
            run=ctx.run,
            pid=process.pid,
            command=argv,
            workdir=str(workdir),
            run_dir=str(ctx.run_dir),
        )
        return PiHandle(
            process,
            kill_wait=1.0,
            result_path=result_path,
            worktrees=self._worktrees,
            worktree=worktree,
            cleanup_policy=ctx.profile.cleanup_worktree,
            capture=capture,
            activity=activity,
            output_log=output_log,
        )

    def record_run(self, record: Path) -> tuple[str, str, str] | None:
        found = read_record(record)
        return None if found is None else (found.board, found.card, found.run)

    async def leftover(self, record: Path) -> Leftover:
        found = read_record(record)
        if found is None:
            return Leftover()
        pgid = found.pgid
        if not group_alive(pgid):
            return Leftover()
        now = await asyncio.to_thread(start_time, pgid)
        if now is not None:
            return Leftover(pgid if now == found.start_time else None)
        latest = found.start_time + found.max_seconds
        members = await asyncio.to_thread(group_start_times, pgid)
        if any(found.start_time <= member <= latest for member in members):
            return Leftover(pgid)
        return Leftover(no_match=True)

    async def end_leftover(self, pgid: int, grace: float) -> bool:
        return await end_group(pgid, grace)
