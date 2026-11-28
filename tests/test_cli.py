"""The command line, run as a process: options, help, version and start errors."""

import json
import os
import re
import socket
import subprocess
from pathlib import Path

from tests.conftest import Folder, program, wait_for
from tests.fake_kaban import FakeKaban


def run(
    args: list[str], cwd: Path, timeout: float = 10
) -> subprocess.CompletedProcess[str]:
    env = {
        key: value for key, value in os.environ.items() if not key.startswith("KABAN_")
    }
    return subprocess.run(
        program() + args,
        cwd=cwd,
        env=env,
        capture_output=True,
        text=True,
        timeout=timeout,
        stdin=subprocess.DEVNULL,
    )


def one_line(stderr: str) -> dict[str, object]:
    lines = stderr.splitlines()
    assert len(lines) == 1, lines
    line: dict[str, object] = json.loads(lines[0])
    return line


def free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port: int = sock.getsockname()[1]
        return port


def test_help(tmp_path: Path) -> None:
    done = run(["--help"], tmp_path)
    assert done.returncode == 0
    for text in ("--config", "--check", "--version", "kaban-dispatcher.toml"):
        assert text in done.stdout
    assert done.stderr == ""
    assert list(tmp_path.iterdir()) == []


def test_version(tmp_path: Path) -> None:
    done = run(["--version"], tmp_path)
    assert done.returncode == 0
    assert re.fullmatch(r"kaban-dispatcher [0-9]+\.[0-9]+\.[0-9]+\n", done.stdout)


def usage_error(folder: Folder, args: list[str]) -> None:
    done = run(args, folder.path)
    assert done.returncode == 2, done.stderr
    assert done.stdout == ""
    line = one_line(done.stderr)
    assert line["event"] == "usage.error"
    assert line["level"] == "error"


def test_usage_errors_send_nothing(kaban: FakeKaban, folder: Folder) -> None:
    config = str(folder.config())
    usage_error(folder, ["--config", config, "--once"])
    usage_error(folder, [config])
    usage_error(folder, ["--config", config, "--config", config])
    usage_error(folder, ["--config", config, "--check", "--check"])
    usage_error(folder, ["--config"])
    usage_error(folder, ["--config="])
    usage_error(folder, ["--help", "--check"])
    usage_error(folder, ["--nonsense"])
    assert kaban.requests == []


def test_missing_configuration_file(kaban: FakeKaban, folder: Folder) -> None:
    missing = folder.path / "missing.toml"
    done = run(["--config", str(missing)], folder.path)
    assert done.returncode == 3
    assert done.stdout == ""
    line = one_line(done.stderr)
    assert line["event"] == "config.invalid"
    assert str(missing) in str(line["message"])
    assert kaban.requests == []


def test_default_file_missing(kaban: FakeKaban, folder: Folder) -> None:
    done = run([], folder.path)
    assert done.returncode == 3
    assert "kaban-dispatcher.toml" in str(one_line(done.stderr)["message"])


def test_configuration_error_line(kaban: FakeKaban, folder: Folder) -> None:
    folder.config(max_runs=0)
    done = run(["--config", str(folder.path / "dispatcher.toml")], folder.path)
    assert done.returncode == 3
    line = one_line(done.stderr)
    assert (line["level"], line["event"], line["key"]) == (
        "error",
        "config.invalid",
        "max_runs",
    )
    assert kaban.requests == []
    assert not (folder.path / "state").exists()


def test_statuses_are_distinct(folder: Folder) -> None:
    assert run(["--nonsense"], folder.path).returncode == 2
    path = folder.config()
    path.write_text(path.read_text().replace('actor = "dispatcher"\n', ""))
    assert run(["--config", str(path)], folder.path).returncode == 3
    folder.config(
        server={"url": f"http://127.0.0.1:{free_port()}"}, timing={"start_timeout": 0}
    )
    assert run(["--config", str(path)], folder.path).returncode == 4


def test_value_after_an_equals_sign(build: FakeKaban, folder: Folder) -> None:
    folder.config()
    program = folder.run("--config=dispatcher.toml", config=None)
    program.wait_line("sweep.finished")
    card = build.card_in("build", "work")
    wait_for(lambda: build.runs("build", card), timeout=3)
    assert build.runs("build", card)[0]["claimed_by"] == "dispatcher"


def test_default_file_name(build: FakeKaban, folder: Folder) -> None:
    folder.config(name="kaban-dispatcher.toml")
    program = folder.run(config=None, name="default")
    program.wait_line("sweep.finished")
    card = build.card_in("build", "work")
    wait_for(lambda: build.runs("build", card), timeout=3)
