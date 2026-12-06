"""Fixtures: the stand-in server, the folder `F`, stand-in commands, the program."""

import contextlib
import json
import os
import shutil
import signal
import subprocess
import sys
import time
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any, Protocol

import pytest

from tests.fake_kaban import FakeKaban

STANDIN_SOURCE = Path(__file__).parent / "standins" / "standin.py"

# Files the tests write (configurations, token files) are private to their owner,
# as the dispatcher requires; the tests that check that rule set modes themselves.
os.umask(0o077)

FAST_TIMING: dict[str, Any] = {
    "sweep_interval": 1,
    "request_timeout": 2,
    "retry_initial": 0.2,
    "retry_max": 1,
    "start_timeout": 5,
    "kill_grace": 1,
    "exit_grace": 1,
    "stop_timeout": 10,
}


def wait_for[T](
    check: Callable[[], T | None], timeout: float = 5, step: float = 0.05
) -> T:
    """Poll until `check` gives a true value; fail after `timeout` seconds."""
    deadline = time.monotonic() + timeout
    while True:
        value = check()
        if value is not None and value:
            return value
        if time.monotonic() > deadline:
            raise AssertionError(f"not reached within {timeout} seconds")
        time.sleep(step)


def toml_value(value: Any) -> str:
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, (int, float)):
        return repr(value)
    if isinstance(value, str):
        return json.dumps(value)
    if isinstance(value, list):
        return "[" + ", ".join(toml_value(item) for item in value) + "]"
    if isinstance(value, dict):
        items = ", ".join(
            f"{json.dumps(k)} = {toml_value(v)}" for k, v in value.items()
        )
        return "{ " + items + " }"
    raise TypeError(type(value))


def toml_text(data: dict[str, Any]) -> str:
    """A small TOML writer for test configurations (tables one level or two deep)."""
    lines: list[str] = []
    tables: list[tuple[str, dict[str, Any]]] = []
    for key, value in data.items():
        if isinstance(value, dict) and key in ("server", "timing", "profiles"):
            tables.append((key, value))
        else:
            lines.append(f"{key} = {toml_value(value)}")
    for name, table in tables:
        if name == "profiles":
            for profile, keys in table.items():
                lines.append(f"\n[profiles.{json.dumps(profile)}]")
                lines.extend(f"{k} = {toml_value(v)}" for k, v in keys.items())
        else:
            lines.append(f"\n[{name}]")
            lines.extend(f"{k} = {toml_value(v)}" for k, v in table.items())
    return "\n".join(lines) + "\n"


class Standin:
    """A copy of the stand-in command and the folder it records into."""

    def __init__(self, folder: Path) -> None:
        self.record = folder / "records"
        self.record.mkdir(parents=True, exist_ok=True)
        self.path = folder / "standin"
        text = STANDIN_SOURCE.read_text()
        self.path.write_text(f"#!{sys.executable}\n{text}")
        self.path.chmod(0o755)

    def starts(self) -> list[dict[str, Any]]:
        found = sorted(
            self.record.glob("start-*.json"), key=lambda p: p.stat().st_mtime
        )
        return [json.loads(path.read_text()) for path in found]

    def start_of(self, card: str) -> dict[str, Any] | None:
        for start in self.starts():
            if start["env"].get("KABAN_CARD") == card:
                return start
        return None

    def signals(self, pid: int) -> list[tuple[str, float]]:
        path = self.record / f"signals-{pid}.txt"
        if not path.exists():
            return []
        found = []
        for line in path.read_text().splitlines():
            name, stamp = line.split()
            found.append((name, float(stamp)))
        return found


def group_alive(pgid: int) -> bool:
    try:
        os.killpg(pgid, 0)
    except ProcessLookupError, PermissionError:
        return False
    return True


def program() -> list[str]:
    script = Path(sys.executable).parent / "kaban-dispatcher"
    if script.exists():
        return [str(script)]
    return [sys.executable, "-m", "kaban_dispatcher"]


class Program:
    """`kaban-dispatcher` run as a process, its standard error kept in a file."""

    def __init__(
        self,
        args: list[str],
        cwd: Path,
        env: dict[str, str],
        name: str,
        umask: int = -1,
    ):
        self.err_path = cwd / f"{name}.stderr"
        self.out_path = cwd / f"{name}.stdout"
        self._err = self.err_path.open("wb")
        self._out = self.out_path.open("wb")
        self.proc = subprocess.Popen(
            program() + args,
            cwd=cwd,
            env=env,
            stdin=subprocess.DEVNULL,
            stdout=self._out,
            stderr=self._err,
            umask=umask,
        )
        self.pid = self.proc.pid
        self.started = time.monotonic()

    def lines(self) -> list[dict[str, Any]]:
        text = self.err_path.read_text()
        return [json.loads(line) for line in text.splitlines() if line.strip()]

    def events(self, event: str, **match: Any) -> list[dict[str, Any]]:
        return [
            line
            for line in self.lines()
            if line["event"] == event
            and all(line.get(k) == v for k, v in match.items())
        ]

    def wait_line(self, event: str, timeout: float = 5, **match: Any) -> dict[str, Any]:
        def first() -> dict[str, Any] | None:
            found = self.events(event, **match)
            return found[0] if found else None

        line = wait_for(first, timeout)
        assert line is not None
        return line

    def signal(self, sig: int = signal.SIGTERM) -> None:
        self.proc.send_signal(sig)

    def wait(self, timeout: float = 15) -> int:
        try:
            return self.proc.wait(timeout=timeout)
        finally:
            self._err.close()
            self._out.close()

    def stdout(self) -> str:
        return self.out_path.read_text()

    def stop(self) -> None:
        if self.proc.poll() is None:
            self.proc.send_signal(signal.SIGTERM)
            try:
                self.proc.wait(timeout=15)
            except subprocess.TimeoutExpired:
                self.proc.kill()
                self.proc.wait(timeout=5)
        self._err.close()
        self._out.close()


class Server(Protocol):
    @property
    def url(self) -> str: ...


class Folder:
    """The folder `F`: configuration `C`, the skills folder, a stand-in `S`."""

    def __init__(self, path: Path, kaban: Server) -> None:
        self.path = path
        self.kaban = kaban
        (path / "skills").mkdir(parents=True, exist_ok=True)
        (path / "skills" / "do-work.md").write_text("Do the work.\n")
        self.standin = Standin(path)
        self.programs: list[Program] = []

    def config(
        self,
        plan: str = "sleep",
        timing: dict[str, Any] | None = None,
        profile: dict[str, Any] | None = None,
        profiles: dict[str, dict[str, Any]] | None = None,
        name: str = "dispatcher.toml",
        **top: Any,
    ) -> Path:
        stand_in: dict[str, Any] = {
            "command": [str(self.standin.path), "{card}", "{run}"],
            "reporter": "agent:stand-in",
            "timeout": 20,
            "env": {"STANDIN_DIR": str(self.standin.record), "STANDIN_PLAN": plan},
        }
        stand_in.update(profile or {})
        data: dict[str, Any] = {"actor": "dispatcher"}
        data.update(top)
        server = data.pop("server", {"url": self.kaban.url})
        data["server"] = server
        data["timing"] = {**FAST_TIMING, **(timing or {})}
        data["profiles"] = {"stand-in": stand_in, **(profiles or {})}
        path = self.path / name
        path.write_text(toml_text(data))
        return path

    def run(
        self,
        *args: str,
        config: Path | str | None = "dispatcher.toml",
        env: dict[str, str] | None = None,
        cwd: Path | None = None,
        name: str = "dispatcher",
        umask: int = -1,
    ) -> Program:
        """Start the program; `config` None gives no `--config` option at all."""
        argv = list(args)
        if config is not None:
            argv = ["--config", str(self.path / config), *argv]
        environment = {
            key: value
            for key, value in os.environ.items()
            if not key.startswith("KABAN_") and key != "DATABEETS_CONFIG"
        }
        environment.setdefault("XDG_CONFIG_HOME", str(self.path / ".empty-xdg-config"))
        environment.update(env or {})
        started = Program(argv, cwd or self.path, environment, name, umask)
        self.programs.append(started)
        return started

    def stop_all(self) -> None:
        for started in self.programs:
            started.stop()


def end_stand_ins(root: Path) -> None:
    """End every stand-in group and child a test started under `root`."""
    for record in root.rglob("start-*.json"):
        with contextlib.suppress(ValueError, KeyError, OSError):
            pgid = json.loads(record.read_text())["pgid"]
            if group_alive(pgid):
                os.killpg(pgid, signal.SIGKILL)
    for child in root.rglob("child-*.txt"):
        with contextlib.suppress(ProcessLookupError, PermissionError, ValueError):
            os.kill(int(child.read_text()), signal.SIGKILL)


@pytest.fixture(autouse=True)
def isolate_databeets_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Keep tests isolated from any live host `~/.config/databeets` files."""
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / ".empty-xdg-config"))
    monkeypatch.delenv("DATABEETS_CONFIG", raising=False)
    monkeypatch.delenv("KABAN_DISPATCHER_CONFIG", raising=False)


@pytest.fixture(autouse=True)
def no_stand_in_left(tmp_path: Path) -> Iterator[None]:
    """Whatever the outcome of a test, nothing it started is left running."""
    yield
    end_stand_ins(tmp_path)


@pytest.fixture
def kaban() -> Iterator[FakeKaban]:
    server = FakeKaban(ping_interval=1.0).start()
    yield server
    server.stop()


@pytest.fixture
def folder(tmp_path: Path, kaban: FakeKaban) -> Iterator[Folder]:
    made = Folder(tmp_path / "F", kaban)
    yield made
    made.stop_all()
    end_stand_ins(made.path)


@pytest.fixture
def build(kaban: FakeKaban) -> FakeKaban:
    """The stand-in server with board `build` created with workflow `W`."""
    kaban.create_board("build")
    return kaban


def make_token() -> str:
    return "kaban_" + os.urandom(32).hex()


def copy_tree(source: Path, target: Path) -> None:
    shutil.copytree(source, target)
