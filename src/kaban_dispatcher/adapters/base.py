"""The adapter boundary: what dispatch needs from a way of starting a harness."""

from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Protocol

from kaban_dispatcher.config import ConfigError, Profile


@dataclass(frozen=True)
class ExitInfo:
    """How a command ended: an exit status or a signal's name, and how long it ran."""

    exit_status: int | None
    signal: str | None
    seconds: float


class StartFailed(Exception):
    """The harness could not be started; `reason` is a short text without tokens."""

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


@dataclass(frozen=True)
class RunContext:
    board: str
    card: str
    run: str
    lane: str
    lane_revision: int
    profile: Profile
    skill_name: str | None
    skill_text: bytes
    card_json: Mapping[str, Any]
    run_json: Mapping[str, Any]
    run_dir: Path
    server_url: str
    reporter_token: str | None
    process_record: Path | None = None  # where the started process is recorded

    @property
    def skill_file(self) -> Path:
        return self.run_dir / "skill.md"

    @property
    def budget_usd(self) -> float | None:
        budget = self.card_json.get("ai_budget_usd")
        return budget if type(budget) in (int, float) else None


class Handle(Protocol):
    pid: int

    async def wait(self) -> ExitInfo: ...

    async def terminate(self) -> None:
        """Send the polite signal to every process the harness started."""
        ...

    async def kill(self) -> None:
        """End every process the harness started, at once."""
        ...

    def alive(self) -> bool:
        """Whether any process the harness started is left."""
        ...


class Adapter(Protocol):
    def check(self, profile: Profile) -> list[ConfigError]:
        """Configuration errors of a profile, found at start-up."""
        ...

    async def start(self, ctx: RunContext) -> Handle:
        """Start the harness for a run; raise `StartFailed` when it cannot start."""
        ...

    async def leftover(self, record: Path) -> int | None:
        """The process group an earlier dispatcher left running for a run, if any.

        Only one whose recorded process is alive with the recorded start time; a
        reused process id is someone else's and is not returned.
        """
        ...

    async def end_leftover(self, pgid: int, grace: float) -> bool:
        """End that group as a command is ended; True when it had to be killed."""
        ...
