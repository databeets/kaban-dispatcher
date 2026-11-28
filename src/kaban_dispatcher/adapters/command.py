"""The command adapter: the profile's argument list, started without a shell."""

import asyncio
import contextlib
import os
import shutil
import signal
from collections.abc import Mapping
from decimal import Decimal
from pathlib import Path

from kaban_dispatcher.adapters.base import ExitInfo, RunContext, StartFailed
from kaban_dispatcher.config import (
    PLACEHOLDERS,
    ConfigError,
    Profile,
    fill_placeholders,
)
from kaban_dispatcher.log import Log
from kaban_dispatcher.process import (
    Process,
    end_group,
    group_alive,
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
    def __init__(self, process: Process, kill_wait: float) -> None:
        self._process = process
        self._kill_wait = kill_wait
        self.pid = process.pid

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

        try:
            process = await Process.start(
                argv,
                workdir,
                env,
                ctx.run_dir / "output.log",
                ctx.profile.output_limit,
                truncated,
            )
        except OSError as error:
            reason = error.strerror or str(error) or type(error).__name__
            raise StartFailed(hide_tokens(reason)[:200]) from None
        started = await asyncio.to_thread(start_time, process.pid)
        if started is not None:
            with contextlib.suppress(OSError):
                write_record(ctx.run_dir, process.pid, started)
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
        return CommandHandle(process, kill_wait=1.0)

    async def leftover(self, run_dir: Path) -> int | None:
        record = read_record(run_dir)
        if record is None:
            return None
        pgid, started = record
        if not group_alive(pgid):
            return None
        if await asyncio.to_thread(start_time, pgid) != started:
            return None  # the id was reused: someone else's process
        return pgid

    async def end_leftover(self, pgid: int, grace: float) -> bool:
        return await end_group(pgid, grace)
