"""Adapter router: dispatches `check` and `start` by `profile.adapter`."""

from collections.abc import Mapping
from pathlib import Path

from kaban_dispatcher.adapters.base import Adapter, Handle, Leftover, RunContext
from kaban_dispatcher.adapters.claude import ClaudeAdapter
from kaban_dispatcher.adapters.command import CommandAdapter
from kaban_dispatcher.config import ConfigError, Profile
from kaban_dispatcher.log import Log


class AdapterRouter:
    """Routes profile operations to `CommandAdapter` or `ClaudeAdapter`."""

    def __init__(
        self,
        log: Log,
        config_dir: Path,
        base_env: Mapping[str, str] | None = None,
    ) -> None:
        self._command = CommandAdapter(log, config_dir, base_env)
        self._claude = ClaudeAdapter(log, config_dir, base_env)
        self._adapters: dict[str, Adapter] = {
            "command": self._command,
            "claude": self._claude,
        }

    def _for(self, profile: Profile) -> Adapter:
        return self._adapters[profile.adapter]

    def check(self, profile: Profile) -> list[ConfigError]:
        return self._for(profile).check(profile)

    async def start(self, ctx: RunContext) -> Handle:
        return await self._for(ctx.profile).start(ctx)

    def record_run(self, record: Path) -> tuple[str, str, str] | None:
        return self._command.record_run(record)

    async def leftover(self, record: Path) -> Leftover:
        return await self._command.leftover(record)

    async def end_leftover(self, pgid: int, grace: float) -> bool:
        return await self._command.end_leftover(pgid, grace)
