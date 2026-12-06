"""Headless Claude Code adapter: JSON result parsing, budget, and git worktrees."""

import asyncio
import json
import math
import os
import shutil
import signal
import unicodedata
from collections.abc import Mapping
from dataclasses import replace
from pathlib import Path
from typing import Any

from kaban_dispatcher.activity import ActivityTracker
from kaban_dispatcher.adapters.base import ExitInfo, Leftover, RunContext, StartFailed
from kaban_dispatcher.adapters.command import (
    command_env,
    decimal_text,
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

_MAX_NOTE_CHARS = 4000
_MAX_COST_USD = 100_000.0
_MIN_STDOUT_CAPTURE = 4 * 1024 * 1024
_MAX_STDOUT_CAPTURE = 64 * 1024 * 1024
_ALLOWED_CC = frozenset(("\t", "\n", "\r"))


def sanitize_note(text: str, *, fallback: str) -> str:
    """Clean a note so Kaban accepts it: <= 4000 chars, valid UTF-8, no bad Cc."""
    safe = hide_tokens(text).encode("utf-8", errors="ignore").decode("utf-8")
    safe = "".join(
        ch for ch in safe if ch in _ALLOWED_CC or unicodedata.category(ch) != "Cc"
    ).strip()
    if not safe:
        return fallback
    if len(safe) > _MAX_NOTE_CHARS:
        cut = safe[: _MAX_NOTE_CHARS - 3].rstrip()
        safe = f"{cut}..." if cut else fallback
    return safe


def append_worktree_summary(note: str, summary: str | None) -> str:
    """Append a worktree diff summary footer while keeping the note <= 4000 chars."""
    if not summary or not summary.strip():
        return note
    footer = sanitize_note(summary, fallback="")
    if not footer:
        return note
    if not note:
        return footer
    sep = "\n\n"
    combined = f"{note}{sep}{footer}"
    if len(combined) <= _MAX_NOTE_CHARS:
        return combined
    budget = _MAX_NOTE_CHARS - len(sep) - len(footer)
    if budget <= 3:
        return footer[:_MAX_NOTE_CHARS]
    cut = note[: budget - 3].rstrip()
    return f"{cut}...{sep}{footer}" if cut else footer


def _extract_result_object(text: str) -> dict[str, Any] | None:
    try:
        parsed = json.loads(text)
    except ValueError:
        parsed = None
    if isinstance(parsed, dict) and parsed.get("type") == "result":
        return parsed
    if isinstance(parsed, list):
        for item in reversed(parsed):
            if isinstance(item, dict) and item.get("type") == "result":
                return item
    for line in reversed(text.splitlines()):
        stripped = line.strip()
        if not stripped.startswith("{"):
            continue
        try:
            obj = json.loads(stripped)
        except ValueError:
            continue
        if isinstance(obj, dict) and obj.get("type") == "result":
            return obj
    return None


def parse_claude_result(raw: bytes, info: ExitInfo) -> ExitInfo:
    """Parse Claude Code `--output-format json` stdout into `ExitInfo` fields."""
    if info.signal is not None:
        return info
    text = raw.decode("utf-8", errors="replace").strip()
    if not text:
        return info
    payload = _extract_result_object(text)
    if payload is None:
        return info

    raw_cost = payload.get("total_cost_usd")
    cost_usd: float | None = None
    if isinstance(raw_cost, (int, float)) and not isinstance(raw_cost, bool):
        val = float(raw_cost)
        if math.isfinite(val) and 0.0 <= val <= _MAX_COST_USD:
            cost_usd = val

    is_error = payload.get("is_error")
    subtype = payload.get("subtype")
    errors_raw = payload.get("errors")
    errors = (
        [item.strip() for item in errors_raw if isinstance(item, str) and item.strip()]
        if isinstance(errors_raw, list)
        else []
    )
    result_raw = payload.get("result")
    result_text = result_raw if isinstance(result_raw, str) else ""

    succeeded = (
        info.exit_status == 0
        and is_error is not True
        and (subtype == "success" or (subtype is None and not errors))
    )
    if succeeded:
        state = "done"
        note = sanitize_note(result_text, fallback="Claude completed the run.")
    else:
        state = "failed"
        detail = "; ".join(errors) if errors else result_text.strip()
        if isinstance(subtype, str) and subtype and subtype != "success":
            raw_note = (
                f"claude ({subtype}): {detail}" if detail else f"claude ({subtype})"
            )
        else:
            raw_note = detail or f"claude failed (exit status {info.exit_status})"
        note = sanitize_note(raw_note, fallback="Claude run failed.")

    return ExitInfo(
        exit_status=info.exit_status,
        signal=info.signal,
        seconds=info.seconds,
        reported_state=state,
        reported_note=note,
        cost_usd=cost_usd,
    )


def effective_budget_usd(ctx: RunContext) -> float | None:
    """Card budget takes precedence over profile `max_budget_usd` when positive."""
    card_budget = ctx.budget_usd
    if (
        card_budget is not None
        and math.isfinite(card_budget)
        and 0 < card_budget <= _MAX_COST_USD
    ):
        return float(card_budget)
    profile_budget = ctx.profile.max_budget_usd
    if (
        profile_budget is not None
        and math.isfinite(profile_budget)
        and 0 < profile_budget <= _MAX_COST_USD
    ):
        return float(profile_budget)
    return None


def _skill_summary(skill_text: bytes) -> str:
    decoded = skill_text.decode("utf-8", errors="replace").strip()
    if not decoded:
        return ""
    lines = [line.strip() for line in decoded.splitlines() if line.strip()]
    summary = " ".join(lines[:4])
    if len(summary) > 400:
        summary = summary[:397].rstrip() + "..."
    return summary


def build_prompt(ctx: RunContext) -> str:
    """Compact user prompt pointing Claude to the run's skill and card files."""
    title = ctx.card_json.get("title")
    repo = ctx.card_json.get("repo")
    change = ctx.card_json.get("change")
    header = f"Work on Kaban card {ctx.card}"
    if isinstance(title, str) and title.strip():
        header += f" ({title.strip()})"
    lines = [
        f"{header} on board {ctx.board}, lane {ctx.lane}, run {ctx.run}.",
        f"Read the full lane instructions at {ctx.skill_file} "
        f"and full card details at {ctx.run_dir / 'card.json'}.",
    ]
    if isinstance(repo, str) and repo.strip():
        lines.append(f"Card repo: {repo.strip()}")
    if isinstance(change, str) and change.strip():
        lines.append(f"Card change: {change.strip()}")
    summary = _skill_summary(ctx.skill_text)
    if summary:
        lines.append(f"Skill summary: {summary}")
    return "\n".join(lines)


def build_system_prompt(
    ctx: RunContext, worktree: WorktreeInfo | None, workdir: Path
) -> str:
    """Operational context appended via `--append-system-prompt`."""
    lines = [
        "You are running non-interactively under kaban-dispatcher.",
        f"Working directory: {workdir}",
        f"Run directory: {ctx.run_dir} (contains card.json, skill.md, run.json).",
    ]
    if worktree is not None:
        lines.append(
            f"Git worktree: {worktree.worktree} on branch {worktree.branch} "
            f"(repo: {worktree.repo}; metadata in {ctx.run_dir / 'worktree.json'})."
        )
    lines.append(
        "Kaban environment variables are set: KABAN_URL, KABAN_BOARD, KABAN_CARD, "
        "KABAN_RUN, KABAN_LANE, KABAN_LANE_REVISION, KABAN_RUNNER, KABAN_ACTOR, "
        "KABAN_RUN_DIR, KABAN_SKILL_FILE (and KABAN_TOKEN / KABAN_SKILL / "
        "KABAN_BUDGET_USD when configured)."
    )
    lines.append(
        "If you need user input, report needs-input with a question via Kaban "
        "directly. Otherwise, you may report your outcome via Kaban or exit cleanly "
        "with a concise summary of your work so the dispatcher can report it."
    )
    return "\n".join(lines)


def build_argv(
    ctx: RunContext,
    config_dir: Path,
    worktree: WorktreeInfo | None,
    workdir: Path,
) -> list[str]:
    """Construct the headless `claude` command line."""
    values = placeholder_values(ctx)
    argv = [fill_placeholders(item, values) for item in ctx.profile.command]
    if "/" in argv[0]:
        argv[0] = os.path.abspath(config_dir / argv[0])
    profile = ctx.profile
    argv.extend(
        [
            "-p",
            build_prompt(ctx),
            "--output-format",
            "json",
            "--no-session-persistence",
            "--add-dir",
            str(ctx.run_dir),
            "--append-system-prompt",
            build_system_prompt(ctx, worktree, workdir),
        ]
    )
    if profile.model is not None:
        argv.extend(["--model", profile.model])
    if profile.effort is not None:
        argv.extend(["--effort", profile.effort])
    if profile.permission_mode is not None:
        argv.extend(["--permission-mode", profile.permission_mode])
    elif profile.yolo:
        argv.append("--dangerously-skip-permissions")
    if profile.allowed_tools:
        argv.extend(["--allowedTools", ",".join(profile.allowed_tools)])
    budget = effective_budget_usd(ctx)
    if budget is not None:
        argv.extend(["--max-budget-usd", decimal_text(budget)])
    return argv


class ClaudeHandle:
    def __init__(
        self,
        process: Process,
        kill_wait: float,
        result_path: Path,
        worktrees: WorktreeManager,
        worktree: WorktreeInfo | None,
        cleanup_policy: str,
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
        self.pid = process.pid
        self.activity = activity
        self.output_log = output_log
        self.worktree_path: Path | None = (
            worktree.worktree if worktree is not None else None
        )

    async def wait(self) -> ExitInfo:
        info = await self._process.wait()
        await self._process.wait_output(self._kill_wait)
        try:
            raw = self._result_path.read_bytes()
        except OSError:
            return info
        parsed = parse_claude_result(raw, info)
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


class ClaudeAdapter:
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

    async def start(self, ctx: RunContext) -> ClaudeHandle:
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
        result_path = ctx.run_dir / "claude-result.json"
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
        return ClaudeHandle(
            process,
            kill_wait=1.0,
            result_path=result_path,
            worktrees=self._worktrees,
            worktree=worktree,
            cleanup_policy=ctx.profile.cleanup_worktree,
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
