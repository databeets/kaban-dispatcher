"""The command adapter: the profile's argument list, started without a shell."""

import asyncio
import os
import shutil
import signal
from collections.abc import Mapping
from decimal import Decimal
from pathlib import Path

from kaban_dispatcher.activity import ActivityTracker
from kaban_dispatcher.adapters.base import ExitInfo, Leftover, RunContext, StartFailed
from kaban_dispatcher.config import (
    PLACEHOLDERS,
    ConfigError,
    Profile,
    fill_placeholders,
)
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


def placeholder_values(ctx: RunContext) -> dict[str, str]:
    return {
        "board": ctx.board,
        "card": ctx.card,
        "run": ctx.run,
        "lane": ctx.lane,
        "run_dir": str(ctx.run_dir),
        "skill_file": str(ctx.skill_file),
    }


def decimal_text(value: float) -> str:
    """A number as a plain decimal, such as `2.5` or `3`."""
    if isinstance(value, int):
        return str(value)
    return format(Decimal(repr(value)), "f")


# What a command gets of the dispatcher's own environment, beside `inherit_env`.
BASE_NAMES = ("PATH", "HOME", "USER", "LOGNAME", "SHELL", "LANG", "TMPDIR", "TERM")


def inherited(base: Mapping[str, str], extra: tuple[str, ...]) -> dict[str, str]:
    """The few variables passed on: the base names, every `LC_*`, and `extra`."""
    return {
        name: value
        for name, value in base.items()
        if (name in BASE_NAMES or name.startswith("LC_") or name in extra)
        and not name.startswith("KABAN_")
    }


def command_env(base: Mapping[str, str], ctx: RunContext) -> dict[str, str]:
    """A minimal environment, then the profile's `env`, then Kaban's settings."""
    env = inherited(base, ctx.profile.inherit_env)
    env.update(ctx.profile.env)
    env.update(
        {
            "KABAN_URL": ctx.server_url.rstrip("/"),
            "KABAN_BOARD": ctx.board,
            "KABAN_CARD": ctx.card,
            "KABAN_RUN": ctx.run,
            "KABAN_LANE": ctx.lane,
            "KABAN_LANE_REVISION": str(ctx.lane_revision),
            "KABAN_RUNNER": ctx.profile.name,
            "KABAN_ACTOR": ctx.profile.reporter,
            "KABAN_NO_CONFIG": "1",
            "KABAN_SKILL_FILE": str(ctx.skill_file),
            "KABAN_RUN_DIR": str(ctx.run_dir),
        }
    )
    if ctx.reporter_token is not None:
        env["KABAN_TOKEN"] = ctx.reporter_token
    if ctx.skill_name is not None:
        env["KABAN_SKILL"] = ctx.skill_name
    if ctx.budget_usd is not None:
        env["KABAN_BUDGET_USD"] = decimal_text(ctx.budget_usd)
    return env


def program_path(
    profile: Profile, config_dir: Path, base_env: Mapping[str, str]
) -> str | None:
    """The program to start, found as at start-up, or None when there is none."""
    program = fill_placeholders(profile.command[0], dict.fromkeys(PLACEHOLDERS, ""))
    if "/" in program:
        path = Path(os.path.abspath(config_dir / program))
        if path.is_file() and os.access(path, os.X_OK):
            return str(path)
        return None
    search = profile.env.get("PATH", base_env.get("PATH", os.defpath))
    return shutil.which(program, path=search) if program else None


class CommandHandle:
    def __init__(
        self,
        process: Process,
        kill_wait: float,
        *,
        activity: ActivityTracker | None = None,
        output_log: Path | None = None,
        worktree_path: Path | None = None,
    ) -> None:
        self._process = process
        self._kill_wait = kill_wait
        self.pid = process.pid
        self.activity = activity
        self.output_log = output_log
        self.worktree_path = worktree_path

    async def wait(self) -> ExitInfo:
        info = await self._process.wait()
        await self._process.wait_output(self._kill_wait)
        return info

    async def terminate(self) -> None:
        self._process.signal_group(signal.SIGTERM)

    async def kill(self) -> None:
        self._process.signal_group(signal.SIGKILL)

    def alive(self) -> bool:
        return self._process.alive()


class CommandAdapter:
    def __init__(
        self, log: Log, config_dir: Path, base_env: Mapping[str, str] | None = None
    ) -> None:
        self._log = log
        self._config_dir = config_dir
        self._base_env = dict(os.environ if base_env is None else base_env)

    def check(self, profile: Profile) -> list[ConfigError]:
        if program_path(profile, self._config_dir, self._base_env) is None:
            key = f"profiles.{profile.name}.command[0]"
            return [
                ConfigError(
                    key,
                    f"{key}: the program is not found or may not be run by this user",
                )
            ]
        return []

    async def start(self, ctx: RunContext) -> CommandHandle:
        values = placeholder_values(ctx)
        argv = [fill_placeholders(item, values) for item in ctx.profile.command]
        if "/" in argv[0]:
            argv[0] = os.path.abspath(self._config_dir / argv[0])
        workdir = ctx.profile.workdir or ctx.run_dir
        env = command_env(self._base_env, ctx)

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
            """Write the process record at once; a failure is logged, not fatal."""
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
                on_activity=activity.record_bytes,
            )
        except OSError as error:
            reason = error.strerror or str(error) or type(error).__name__
            raise StartFailed(hide_tokens(reason)[:200]) from None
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
        return CommandHandle(
            process, kill_wait=1.0, activity=activity, output_log=output_log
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
            # The id was reused when the start time differs: someone else's.
            return Leftover(pgid if now == found.start_time else None)
        # No process has the id but its group has members. They are the command's
        # only if one of them started while the command could be alive; a member
        # whose start time cannot be read does not count.
        latest = found.start_time + found.max_seconds
        members = await asyncio.to_thread(group_start_times, pgid)
        if any(found.start_time <= member <= latest for member in members):
            return Leftover(pgid)
        return Leftover(no_match=True)

    async def end_leftover(self, pgid: int, grace: float) -> bool:
        return await end_group(pgid, grace)
