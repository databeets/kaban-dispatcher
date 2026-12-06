"""The adapter boundary, the run folder, placeholders and the command's environment."""

import io
import json
import stat
from pathlib import Path
from typing import Any

from kaban_dispatcher.adapters.base import (
    Adapter,
    ExitInfo,
    Handle,
    Leftover,
    RunContext,
)
from kaban_dispatcher.adapters.command import (
    CommandAdapter,
    command_env,
    decimal_text,
    placeholder_values,
)
from kaban_dispatcher.config import ConfigError, Profile, fill_placeholders
from kaban_dispatcher.log import Log
from kaban_dispatcher.rundir import create_run_dir, run_dir_path
from tests.conftest import make_token


class RecordingHandle:
    pid = 42

    async def wait(self) -> ExitInfo:
        return ExitInfo(0, None, 0.0)

    async def terminate(self) -> None:
        pass

    async def kill(self) -> None:
        pass

    def alive(self) -> bool:
        return False


class RecordingAdapter:
    def record_run(self, record: Path) -> tuple[str, str, str] | None:
        return None

    async def leftover(self, record: Path) -> Leftover:
        return Leftover()

    async def end_leftover(self, pgid: int, grace: float) -> bool:
        return False

    def __init__(self) -> None:
        self.started: list[RunContext] = []

    def check(self, profile: Profile) -> list[ConfigError]:
        return []

    async def start(self, ctx: RunContext) -> RecordingHandle:
        self.started.append(ctx)
        return RecordingHandle()


def test_a_test_adapter_satisfies_the_protocols() -> None:
    adapter: Adapter = RecordingAdapter()
    handle: Handle = RecordingHandle()
    assert adapter.check(profile()) == [] and handle.pid == 42


def profile(**changes: Any) -> Profile:
    values: dict[str, Any] = {
        "name": "stand-in",
        "command": ("S", "{card}", "{run}"),
        "reporter": "agent:stand-in",
        "reporter_token_file": None,
        "workdir": None,
        "timeout": 20,
        "max_parallel": 1,
        "output_limit": 1024,
        "env": {},
    }
    values.update(changes)
    return Profile(**values)


def context(run_dir: Path, **changes: Any) -> RunContext:
    values: dict[str, Any] = {
        "board": "build",
        "card": "task-0007",
        "run": "r1",
        "lane": "work",
        "lane_revision": 2,
        "profile": profile(),
        "skill_name": "do-work",
        "skill_text": b"Do the work.\n",
        "card_json": {"id": "task-0007", "ai_budget_usd": None, "body": ""},
        "run_json": {"id": "r1", "state": "claimed"},
        "run_dir": run_dir,
        "server_url": "http://127.0.0.1:4555/",
        "reporter_token": None,
    }
    values.update(changes)
    return RunContext(**values)


# -- the run folder -----------------------------------------------------------


def test_run_folder_path_modes_and_files(tmp_path: Path) -> None:
    token = make_token()
    path = run_dir_path(tmp_path, "build", "task-0007", "r1", "2026-11-28T10:00:00Z")
    assert path == tmp_path / "runs" / "build" / "task-0007" / "r1-20261128T100000Z"
    run_json = {"id": "r1", "state": "claimed"}
    card_json = {"id": "task-0007", "lane": "work", "body": "Steps"}
    create_run_dir(tmp_path, path, run_json, card_json, b"Do the work.\n")
    assert stat.S_IMODE(path.stat().st_mode) == 0o700
    for name in ("run.json", "card.json", "skill.md", "output.log"):
        assert stat.S_IMODE((path / name).stat().st_mode) == 0o600
        assert token not in (path / name).read_text()
    assert json.loads((path / "run.json").read_text()) == run_json
    assert json.loads((path / "card.json").read_text()) == card_json
    assert (path / "skill.md").read_bytes() == b"Do the work.\n"


def test_empty_skill_file(tmp_path: Path) -> None:
    path = run_dir_path(tmp_path, "build", "task-0007", "r1", "2026-11-28T10:00:00Z")
    create_run_dir(tmp_path, path, {}, {}, b"")
    assert (path / "skill.md").read_bytes() == b""


def test_folder_names_cannot_leave_the_state_folder(tmp_path: Path) -> None:
    for board, card in (("..", "x"), ("build", "../x"), ("build", ".x")):
        try:
            run_dir_path(tmp_path, board, card, "r1", "2026-11-28T10:00:00Z")
        except OSError:
            continue
        raise AssertionError((board, card))


# -- placeholders -------------------------------------------------------------


def test_every_placeholder(tmp_path: Path) -> None:
    ctx = context(tmp_path / "run")
    values = placeholder_values(ctx)
    command = [
        "{board}",
        "--card={card}",
        "{run}",
        "{lane}",
        "{run_dir}",
        "{skill_file}",
    ]
    filled = [fill_placeholders(item, values) for item in command]
    assert filled == [
        "build",
        "--card=task-0007",
        "r1",
        "work",
        str(tmp_path / "run"),
        str(tmp_path / "run" / "skill.md"),
    ]
    assert fill_placeholders("{{card}}", values) == "{card}"
    assert fill_placeholders("}}{{x{{", values) == "}{x{"


def test_arguments_with_spaces_and_shell_characters_stay_whole(tmp_path: Path) -> None:
    values = placeholder_values(context(tmp_path))
    for text in ("a b", "$HOME", "x;echo y", "*", "", "'q' \"d\""):
        assert fill_placeholders(text, values) == text


# -- the environment ----------------------------------------------------------


def test_environment(tmp_path: Path) -> None:
    token = make_token()
    base = {
        "PATH": "/usr/bin",
        "HOME": "/h",
        "LC_CTYPE": "C",
        "CHECK_MARK": "kept",
        "SSH_AUTH_SOCK": "/agent",
        "CLOUD_SECRET": "s",
        "KABAN_TOKEN_FILE": "/nowhere",
        "KABAN_PORT": "1",
        "KABAN_NO_CONFIG": "0",
        "HARNESS_MODE": "outer",
    }
    ctx = context(
        tmp_path / "run",
        profile=profile(
            env={"HARNESS_MODE": "test"}, inherit_env=("CHECK_MARK", "NOT_SET")
        ),
        reporter_token=token,
        card_json={"id": "task-0007", "ai_budget_usd": 2.5},
    )
    env = command_env(base, ctx)
    assert {name: env[name] for name in env if not name.startswith("KABAN_")} == {
        "PATH": "/usr/bin",
        "HOME": "/h",
        "LC_CTYPE": "C",
        "CHECK_MARK": "kept",
        "HARNESS_MODE": "test",
    }
    assert "KABAN_TOKEN_FILE" not in env and "KABAN_PORT" not in env
    assert {name: env[name] for name in env if name.startswith("KABAN_")} == {
        "KABAN_URL": "http://127.0.0.1:4555",
        "KABAN_BOARD": "build",
        "KABAN_CARD": "task-0007",
        "KABAN_RUN": "r1",
        "KABAN_LANE": "work",
        "KABAN_LANE_REVISION": "2",
        "KABAN_RUNNER": "stand-in",
        "KABAN_ACTOR": "agent:stand-in",
        "KABAN_NO_CONFIG": "1",
        "KABAN_TOKEN": token,
        "KABAN_SKILL": "do-work",
        "KABAN_SKILL_FILE": str(tmp_path / "run" / "skill.md"),
        "KABAN_RUN_DIR": str(tmp_path / "run"),
        "KABAN_BUDGET_USD": "2.5",
    }


def test_unset_without_values(tmp_path: Path) -> None:
    env = command_env({}, context(tmp_path, skill_name=None))
    assert env["KABAN_NO_CONFIG"] == "1"
    for name in ("KABAN_TOKEN", "KABAN_SKILL", "KABAN_BUDGET_USD"):
        assert name not in env


def test_budget_as_a_decimal() -> None:
    assert [decimal_text(v) for v in (2.5, 3, 0.00001, 2.0)] == [
        "2.5",
        "3",
        "0.00001",
        "2.0",
    ]


def test_check_reports_a_missing_program(tmp_path: Path) -> None:
    adapter = CommandAdapter(Log(io.StringIO()), tmp_path, {"PATH": str(tmp_path)})
    (error,) = adapter.check(profile(command=("no-such-program-here",)))
    assert error.key == "profiles.stand-in.command[0]"
