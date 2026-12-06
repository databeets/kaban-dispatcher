"""The command line, run as a process: options, help, version and start errors."""

import json
import os
import re
import socket
import subprocess
from pathlib import Path

from kaban_dispatcher.cli import default_config_path, parse_args
from tests.conftest import Folder, program, wait_for
from tests.fake_kaban import FakeKaban


def run(
    args: list[str],
    cwd: Path,
    timeout: float = 10,
    env: dict[str, str] | None = None,
) -> subprocess.CompletedProcess[str]:
    clean_env = {
        key: value
        for key, value in os.environ.items()
        if not key.startswith("KABAN_") and key != "DATABEETS_CONFIG"
    }
    clean_env["XDG_CONFIG_HOME"] = str(cwd / ".empty-xdg-config")
    if env is not None:
        clean_env.update(env)
    return subprocess.run(
        program() + args,
        cwd=cwd,
        env=clean_env,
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
    for text in (
        "--config",
        "--check",
        "--version",
        "KABAN_DISPATCHER_CONFIG",
        "~/.config/databeets/dispatcher.toml",
        "~/.config/databeets/config.toml",
        "kaban-dispatcher.toml",
    ):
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


def test_default_config_resolution_precedence(tmp_path: Path) -> None:
    fake_home = tmp_path / "home"
    xdg_dir = tmp_path / "xdg"
    home_databeets = fake_home / ".config" / "databeets"
    xdg_databeets = xdg_dir / "databeets"
    home_databeets.mkdir(parents=True)
    xdg_databeets.mkdir(parents=True)

    # 4. Fallback to CWD kaban-dispatcher.toml when nothing exists.
    assert default_config_path({"HOME": str(fake_home)}) == Path(
        "kaban-dispatcher.toml"
    )

    # 3b. $HOME/.config/databeets/config.toml WITHOUT [dispatcher] is skipped.
    home_shared = home_databeets / "config.toml"
    home_shared.write_text('url = "http://127.0.0.1:4180"\n')
    assert default_config_path({"HOME": str(fake_home)}) == Path(
        "kaban-dispatcher.toml"
    )

    # 3a. $HOME/.config/databeets/config.toml WITH any of [dispatcher], [agents],
    # [runners], [profiles] is selected.
    for section_toml in (
        '[dispatcher]\nactor = "dispatcher"\n',
        '[agents]\nharness = "claude"\n',
        '[runners.custom]\nmodel = "x"\n',
        '[profiles.custom]\ncommand = ["echo"]\n',
    ):
        home_shared.write_text(section_toml)
        assert default_config_path({"HOME": str(fake_home)}) == home_shared

    # XDG_CONFIG_HOME overrides HOME for config.toml and dispatcher.toml.
    xdg_shared = xdg_databeets / "config.toml"
    xdg_shared.write_text('[dispatcher]\nactor = "dispatcher"\n')
    assert (
        default_config_path({"HOME": str(fake_home), "XDG_CONFIG_HOME": str(xdg_dir)})
        == xdg_shared
    )

    # 2. dispatcher.toml overrides shared config.toml.
    home_disp = home_databeets / "dispatcher.toml"
    home_disp.write_text('actor = "dispatcher"\n')
    assert default_config_path({"HOME": str(fake_home)}) == home_disp

    xdg_disp = xdg_databeets / "dispatcher.toml"
    xdg_disp.write_text('actor = "dispatcher"\n')
    assert (
        default_config_path({"HOME": str(fake_home), "XDG_CONFIG_HOME": str(xdg_dir)})
        == xdg_disp
    )

    # 1. KABAN_DISPATCHER_CONFIG overrides everything (with ~ expansion); empty ignored.
    assert (
        default_config_path(
            {
                "HOME": str(fake_home),
                "XDG_CONFIG_HOME": str(xdg_dir),
                "KABAN_DISPATCHER_CONFIG": "",
            }
        )
        == xdg_disp
    )
    assert default_config_path(
        {
            "HOME": str(fake_home),
            "XDG_CONFIG_HOME": str(xdg_dir),
            "KABAN_DISPATCHER_CONFIG": "~/custom.toml",
        }
    ) == (fake_home / "custom.toml")

    # 0. Explicit --config overrides KABAN_DISPATCHER_CONFIG.
    args = parse_args(
        ["--config", "~/explicit.toml"],
        env={
            "HOME": str(fake_home),
            "XDG_CONFIG_HOME": str(xdg_dir),
            "KABAN_DISPATCHER_CONFIG": "~/custom.toml",
        },
    )
    assert args.config == fake_home / "explicit.toml"


def test_env_and_xdg_config_dispatch_end_to_end(
    build: FakeKaban, folder: Folder
) -> None:
    # KABAN_DISPATCHER_CONFIG selects a custom path and runs without --config.
    custom = folder.config(name="custom-disp.toml")
    prog1 = folder.run(
        config=None,
        env={"KABAN_DISPATCHER_CONFIG": str(custom)},
        name="from-env",
    )
    prog1.wait_line("sweep.finished")
    prog1.signal()
    assert prog1.wait() == 0

    # $XDG_CONFIG_HOME/databeets/dispatcher.toml runs without --config.
    xdg = folder.path / "xdg"
    databeets = xdg / "databeets"
    databeets.mkdir(parents=True)
    xdg_disp = databeets / "dispatcher.toml"
    xdg_disp.write_text((folder.path / "custom-disp.toml").read_text())
    # Copy skills beside xdg_disp since relative skills_dir resolves from config file.
    (databeets / "skills").mkdir()
    (databeets / "skills" / "do-work.md").write_text("Do the work.\n")
    prog2 = folder.run(
        config=None,
        env={"XDG_CONFIG_HOME": str(xdg)},
        name="from-xdg-dispatcher",
    )
    prog2.wait_line("sweep.finished")
    prog2.signal()
    assert prog2.wait() == 0


def test_shared_config_toml_discovered_and_claims_card(
    build: FakeKaban, folder: Folder
) -> None:
    xdg = folder.path / "xdg"
    databeets = xdg / "databeets"
    databeets.mkdir(parents=True)
    shared = databeets / "config.toml"
    shared.write_text(
        f'url = "{build.url}"\n'
        f'skills = ["{folder.path / "skills"}"]\n'
        "[server]\n"
        "port = 4180\n"
        "[agents]\n"
        'harness = "claude"\n'
        "[dispatcher]\n"
        'actor = "dispatcher"\n'
        f'state_dir = "{folder.path / "shared-state"}"\n'
        "[dispatcher.timing]\n"
        "sweep_interval = 1\n"
        "start_timeout = 5\n"
        "[dispatcher.profiles.stand-in]\n"
        f'command = ["{folder.standin.path}", "{{card}}", "{{run}}"]\n'
        'reporter = "agent:stand-in"\n'
        "timeout = 20\n"
        f'env = {{ STANDIN_DIR = "{folder.standin.record}", STANDIN_PLAN = "sleep" }}\n'
    )
    shared.chmod(0o600)
    program = folder.run(
        config=None,
        env={"XDG_CONFIG_HOME": str(xdg)},
        name="from-shared-config",
    )
    program.wait_line("sweep.finished")
    card = build.card_in("build", "work")
    wait_for(lambda: build.runs("build", card), timeout=3)
    assert build.runs("build", card)[0]["claimed_by"] == "dispatcher"
    program.signal()
    assert program.wait() == 0


def test_shared_config_without_dispatcher_falls_back_to_cwd_and_inherits_url(
    build: FakeKaban, folder: Folder
) -> None:
    xdg = folder.path / "xdg"
    databeets = xdg / "databeets"
    databeets.mkdir(parents=True)
    (databeets / "config.toml").write_text(f'url = "{build.url}"\n')
    # Legacy CWD kaban-dispatcher.toml omits server.url and inherits build.url.
    cfg = folder.config(name="kaban-dispatcher.toml", server={})
    assert "url" not in cfg.read_text()
    program = folder.run(
        config=None,
        env={"XDG_CONFIG_HOME": str(xdg)},
        name="fallback-cwd",
    )
    program.wait_line("sweep.finished")
    card = build.card_in("build", "work")
    wait_for(lambda: build.runs("build", card), timeout=3)
    assert build.runs("build", card)[0]["claimed_by"] == "dispatcher"
    program.signal()
    assert program.wait() == 0


def test_minimal_shared_config_discovered_checks_warns_and_dispatches(
    kaban: FakeKaban, folder: Folder
) -> None:
    from tests.fake_kaban import workflow_w

    kaban.create_board(
        "build",
        workflow_w(
            lane_work={"skill": None, "runner": None},
            lane_other={"skill": "do-work", "runner": "missing-runner"},
        ),
    )
    (folder.path / "skills" / "work.md").write_text("Work skill.\n")
    fake_home = folder.path / "home"
    databeets = fake_home / ".config" / "databeets"
    databeets.mkdir(parents=True)
    brain = fake_home / "org-brain"
    brain.mkdir()
    shared = databeets / "config.toml"
    shared.write_text(
        f'url = "{kaban.url}"\n'
        'org_brain = "~/org-brain"\n'
        f'skills = ["{folder.path / "skills"}"]\n'
        'unknown_top_flag = "ignored"\n'
        "[agents]\n"
        'harness = "command"\n'
        f'command = ["{folder.standin.path}", "{{card}}", "{{run}}"]\n'
        "yolo = true\n"
        "env = { "
        f'STANDIN_DIR = "{folder.standin.record}", '
        'STANDIN_PLAN = "report:done;exit:0" '
        "}\n"
        "[timing]\n"
        "sweep_interval = 1\n"
        "start_timeout = 5\n"
    )
    shared.chmod(0o644)

    env = {"HOME": str(fake_home), "XDG_CONFIG_HOME": ""}
    check_prog = folder.run("--check", config=None, env=env, name="min-check")
    assert check_prog.wait(timeout=10) == 0
    warn_lines = check_prog.events("config.unknown_key")
    assert [w["key"] for w in warn_lines] == ["unknown_top_flag"]

    prog = folder.run(config=None, env=env, name="min-run")
    prog.wait_line("config.unknown_key", timeout=5)
    assert [w["key"] for w in prog.events("config.unknown_key")] == ["unknown_top_flag"]
    prog.wait_line("sweep.finished")
    card = kaban.card_in("build", "work")
    wait_for(lambda: kaban.card_lane("build", card) == "review", timeout=5)
    start = folder.standin.start_of(card)
    assert start is not None
    assert start["env"]["KABAN_SKILL"] == "work"
    assert start["env"]["KABAN_RUNNER"] == "default"
    assert start["env"]["KABAN_ACTOR"] == "dispatcher"
    assert start["cwd"] == os.path.realpath(brain)
    prog.signal()
    assert prog.wait() == 0
