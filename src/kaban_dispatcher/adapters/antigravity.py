"""Headless Antigravity (`agy`) adapter: live stream-json parsing and git worktrees."""

import asyncio
import json
import os
import shutil
import signal
import threading
from collections.abc import Mapping
from dataclasses import replace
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


def _unwrap_result_object(obj: Any) -> dict[str, Any] | None:
    if not isinstance(obj, dict):
        return None
    if "event" in obj:
        if obj.get("event") == "result":
            inner = obj.get("result")
            if isinstance(inner, dict) and isinstance(inner.get("status"), str):
                return inner
        return None
    if isinstance(obj.get("status"), str):
        return obj
    return None


def _record_step_update(obj: dict[str, Any], activity: ActivityTracker) -> None:
    """Extract step metadata from an `agy` `step_update` event into `activity`."""
    nested = obj.get("step_update")
    if isinstance(nested, dict):
        raw_index = nested.get("step_index")
        step_index = raw_index if type(raw_index) is int else None
        tool_name = nested.get("tool_name")
        step_type = nested.get("step_type")
        state = nested.get("state")
        label = ""
        if isinstance(tool_name, str) and tool_name.strip():
            label = tool_name.strip()
        elif isinstance(step_type, str) and step_type.strip():
            label = step_type.strip()
        if step_index is not None and label:
            summary: str | None = f"Step {step_index} · {label}"
        elif step_index is not None:
            summary = f"Step {step_index}"
        elif label:
            summary = label
        elif isinstance(state, str) and state.strip():
            summary = state.strip()
        else:
            summary = None
        activity.record_step(step_index, summary)
        return

    raw_index = (
        obj.get("step_index") if type(obj.get("step_index")) is int else obj.get("step")
    )
    step_index = raw_index if type(raw_index) is int else None
    raw_label = (
        obj.get("tool_name")
        or obj.get("step_type")
        or obj.get("detail")
        or obj.get("status")
    )
    label = (
        raw_label.strip() if isinstance(raw_label, str) and raw_label.strip() else ""
    )
    if step_index is not None and label:
        summary = f"Step {step_index} · {label}"
    elif step_index is not None:
        summary = f"Step {step_index}"
    elif label:
        summary = label
    else:
        summary = None
    activity.record_step(step_index, summary)


class _ResultCapture:
    """Thread-safe holder for streaming result & step events from `agy` stdout."""

    def __init__(self, activity: ActivityTracker | None = None) -> None:
        self._lock = threading.Lock()
        self._latest: dict[str, Any] | None = None
        self._activity = activity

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
        if obj.get("event") == "step_update":
            if self._activity is not None:
                _record_step_update(obj, self._activity)
            return
        parsed = _unwrap_result_object(obj)
        if parsed is not None:
            with self._lock:
                self._latest = parsed

    def latest(self) -> dict[str, Any] | None:
        with self._lock:
            return self._latest


def _extract_result_object(text: str) -> dict[str, Any] | None:
    try:
        parsed = json.loads(text)
    except ValueError:
        parsed = None
    unwrapped = _unwrap_result_object(parsed)
    if unwrapped is not None:
        return unwrapped
    for line in reversed(text.splitlines()):
        stripped = line.strip()
        if not stripped.startswith("{"):
            continue
        try:
            obj = json.loads(stripped)
        except ValueError:
            continue
        unwrapped = _unwrap_result_object(obj)
        if unwrapped is not None:
            return unwrapped
    return None


def _denied_action_label(item: Any) -> str:
    if isinstance(item, Mapping):
        for key in ("display_name", "action"):
            val = item.get(key)
            if isinstance(val, str) and val.strip():
                return val.strip()
    return str(item)


def _exit_info_from_payload(payload: dict[str, Any], info: ExitInfo) -> ExitInfo:
    if info.signal is not None:
        return info

    status = payload.get("status")
    response_raw = payload.get("response")
    response_text = response_raw if isinstance(response_raw, str) else ""
    error_raw = payload.get("error")
    error_text = error_raw if isinstance(error_raw, str) else ""
    denied = payload.get("denied_actions")

    if info.exit_status == 0 and status == "SUCCESS":
        if isinstance(denied, list) and len(denied) > 0 and not response_text.strip():
            names = [_denied_action_label(item) for item in denied]
            state = "failed"
            note = sanitize_note(
                f"Antigravity stopped with denied actions: {', '.join(names)}",
                fallback="Antigravity stopped with denied actions.",
            )
        else:
            state = "done"
            note = sanitize_note(response_text, fallback="Completed by antigravity.")
    else:
        state = "failed"
        fallback = (
            f"Antigravity failed (exit status {info.exit_status})."
            if info.exit_status not in (None, 0)
            else f"Antigravity failed (status {status})."
        )
        candidate = sanitize_note(error_text, fallback="") if error_text else ""
        if not candidate and response_text:
            candidate = sanitize_note(response_text, fallback="")
        note = candidate or fallback

    return ExitInfo(
        exit_status=info.exit_status,
        signal=info.signal,
        seconds=info.seconds,
        reported_state=state,
        reported_note=note,
        cost_usd=None,
    )


def parse_antigravity_result(raw: bytes, info: ExitInfo) -> ExitInfo:
    """Parse `agy -p --output-format stream-json` (or `json`) stdout into `ExitInfo`."""
    if info.signal is not None:
        return info
    text = raw.decode("utf-8", errors="replace").strip()
    if not text:
        return info
    payload = _extract_result_object(text)
    if payload is None:
        return info
    return _exit_info_from_payload(payload, info)


def build_antigravity_prompt(
    ctx: RunContext, worktree: WorktreeInfo | None, workdir: Path
) -> str:
    """Fold operational/worktree context and task prompt into a single `-p` prompt."""
    return f"{build_system_prompt(ctx, worktree, workdir)}\n\n{build_prompt(ctx)}"


def build_argv(
    ctx: RunContext,
    config_dir: Path,
    worktree: WorktreeInfo | None,
    workdir: Path,
) -> list[str]:
    """Construct the headless `agy` command line."""
    values = placeholder_values(ctx)
    argv = [fill_placeholders(item, values) for item in ctx.profile.command]
    if "/" in argv[0]:
        argv[0] = os.path.abspath(config_dir / argv[0])
    profile = ctx.profile
    argv.extend(
        [
            "-p",
            build_antigravity_prompt(ctx, worktree, workdir),
            "--output-format",
            "stream-json",
            "--add-dir",
            str(ctx.run_dir),
        ]
    )
    if profile.model is not None:
        argv.extend(["--model", profile.model])
    if profile.effort is not None:
        argv.extend(["--effort", profile.effort])
    if profile.mode is not None:
        argv.extend(["--mode", profile.mode])
    if profile.sandbox:
        argv.append("--sandbox")
    if profile.skip_permissions or profile.yolo:
        argv.append("--dangerously-skip-permissions")
    return argv


class AntigravityHandle:
    def __init__(
        self,
        process: Process,
        kill_wait: float,
        result_path: Path,
        worktrees: WorktreeManager,
        worktree: WorktreeInfo | None,
        cleanup_policy: str,
        capture: _ResultCapture | None = None,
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
        payload = self._capture.latest() if self._capture is not None else None
        if payload is not None:
            parsed = _exit_info_from_payload(payload, info)
        else:
            try:
                raw = self._result_path.read_bytes()
            except OSError:
                return info
            parsed = parse_antigravity_result(raw, info)
        if parsed.reported_state is not None and self._worktree is not None:
            summary = await self._worktrees.diff_summary(self._worktree)
            if summary is not None:
                parsed = replace(
                    parsed,
                    reported_note=append_worktree_summary(
                        parsed.reported_note or "", summary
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


class AntigravityAdapter:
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

    async def start(self, ctx: RunContext) -> AntigravityHandle:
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
        result_path = ctx.run_dir / "antigravity-result.json"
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
        capture = _ResultCapture(activity=activity)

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
        return AntigravityHandle(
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
