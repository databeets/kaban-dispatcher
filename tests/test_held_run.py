"""The life of a held run, through the program, with stand-in commands."""

import json
import os
import shutil
import stat
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

from tests.conftest import Folder, wait_for
from tests.fake_kaban import FakeKaban, workflow_w
from tests.test_dispatch import quiet, started


def ended(build: FakeKaban, card: str, timeout: float = 6) -> dict[str, Any]:
    def check() -> dict[str, Any] | None:
        runs = build.runs("build", card)
        return (
            runs[0] if runs and runs[0]["state"] not in ("claimed", "running") else None
        )

    return wait_for(check, timeout=timeout)


def start_of(folder: Folder, card: str) -> dict[str, Any]:
    return wait_for(lambda: folder.standin.start_of(card))


def test_a_command_that_reports_done(build: FakeKaban, folder: Folder) -> None:
    program = started(folder, plan="report:done:All good.;exit:0")
    card = build.card_in("build", "work")
    run = ended(build, card)
    assert (run["state"], run["ended_by"], run["note"]) == (
        "done",
        "agent:stand-in",
        "All good.",
    )
    wait_for(lambda: build.card_lane("build", card) == "review", timeout=3)
    events = build.run_events(card, "r1")
    assert [event["state"] for event in events] == ["claimed", "running", "done"]
    assert events[1]["actor"] == "dispatcher"
    moved = [e for e in build.events if e["kind"] == "card.moved" and e["card"] == card]
    assert (moved[-1]["from"], moved[-1]["lane"], moved[-1]["actor"]) == (
        "work",
        "review",
        "dispatcher",
    )
    line = program.wait_line("card.moved", card=card)
    assert (line["outcome"], line["from"], line["to"]) == ("done", "work", "review")
    run_ended = program.wait_line("run.ended", card=card)
    assert (run_ended["state"], run_ended["end_reason"], run_ended["ended_by"]) == (
        "done",
        "reported",
        "agent:stand-in",
    )


def test_exit_without_an_outcome(build: FakeKaban, folder: Folder) -> None:
    program = started(folder, plan="marker;exit:3")
    card = build.card_in("build", "work")
    run = ended(build, card)
    assert (run["state"], run["ended_by"], run["cost_usd"]) == (
        "failed",
        "dispatcher",
        None,
    )
    assert run["note"].startswith("kaban-dispatcher: ")
    assert "exit status 3" in run["note"]
    wait_for(lambda: build.card_lane("build", card) == "broken", timeout=3)
    start = start_of(folder, card)
    begun = program.wait_line("command.started", card=card)
    assert begun["pid"] == start["pid"] and begun["command"] == start["argv"]
    done = program.wait_line("command.ended", card=card)
    assert (done["exit_status"], done["signal"]) == (3, None)
    assert program.wait_line("run.reported", card=card)["reason"] == "no-outcome"
    assert "secret-output-marker" not in run["note"]
    assert "secret-output-marker" not in program.err_path.read_text()
    output = Path(start["env"]["KABAN_RUN_DIR"]) / "output.log"
    assert "secret-output-marker" in output.read_text()


def test_zero_exit_without_an_outcome(build: FakeKaban, folder: Folder) -> None:
    started(folder, plan="exit:0")
    card = build.card_in("build", "work")
    assert "exit status 0" in ended(build, card)["note"]


def test_killed_by_a_signal(build: FakeKaban, folder: Folder) -> None:
    started(folder, plan="kill-self:SIGKILL")
    card = build.card_in("build", "work")
    run = ended(build, card)
    assert run["note"].startswith("kaban-dispatcher: ")
    assert "signal SIGKILL" in run["note"]


def test_past_its_time_limit(build: FakeKaban, folder: Folder) -> None:
    program = started(folder, plan="sleep", profile={"timeout": 2})
    card = build.card_in("build", "work")
    start = start_of(folder, card)
    signals = wait_for(lambda: folder.standin.signals(start["pid"]), timeout=5)
    assert signals[0][0] == "SIGTERM"
    # From the process's start as the dispatcher saw it (the stand-in itself may
    # take a moment to boot on a busy machine before it notes its own start).
    began = line_time(program.wait_line("command.started", card=card)["at"])
    assert 2 - 0.1 <= signals[0][1] - began <= 3.5
    run = ended(build, card)
    assert "time limit of 2 seconds" in run["note"]
    assert (run["cost_usd"], run["question"]) == (None, None)
    assert program.wait_line("command.stopping", card=card)["reason"] == "timeout"
    assert program.wait_line("run.reported", card=card)["reason"] == "timeout"


def test_a_command_that_ignores_the_polite_signal(
    build: FakeKaban, folder: Folder
) -> None:
    program = started(folder, plan="ignore-term;child;sleep", profile={"timeout": 2})
    card = build.card_in("build", "work")
    start = start_of(folder, card)
    child_file = folder.standin.record / f"child-{start['pid']}.txt"
    wait_for(lambda: child_file.exists() and child_file.read_text() != "")
    child = int(child_file.read_text())
    program.wait_line("command.killed", card=card, timeout=6)
    killed_at = time.time()
    (term,) = folder.standin.signals(start["pid"])
    assert term[0] == "SIGTERM"
    assert 0.8 <= killed_at - term[1] <= 2.3
    run = ended(build, card)
    assert run["state"] == "failed"
    for pid in (start["pid"], child):
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            continue
        raise AssertionError(f"{pid} is still running")


def test_a_program_removed_before_the_start(build: FakeKaban, folder: Folder) -> None:
    copy = folder.path / "standin-copy"
    shutil.copy(folder.standin.path, copy)
    program = started(folder, profile={"command": [str(copy), "{card}"]})
    copy.unlink()
    card = build.card_in("build", "work")
    run = ended(build, card)
    assert (run["state"], run["started"]) == ("failed", None)
    assert "could not be started" in run["note"]
    program.wait_line("command.start-failed", card=card)
    assert [e["state"] for e in build.run_events(card, "r1")] == ["claimed", "failed"]


def test_the_owner_ends_a_stuck_run(build: FakeKaban, folder: Folder) -> None:
    program = started(folder)
    card = build.card_in("build", "work")
    start = start_of(folder, card)
    wait_for(lambda: build.runs("build", card)[0]["state"] == "running")
    build.report("build", card, "r1", "failed", actor="owner", note="Stop.")
    reported = time.time()
    signals = wait_for(lambda: folder.standin.signals(start["pid"]), timeout=5)
    assert 1 - 0.3 <= signals[0][1] - reported <= 1 + 2
    assert program.wait_line("command.stopping", card=card)["reason"] == "run-ended"
    wait_for(lambda: build.card_lane("build", card) == "broken")
    assert build.runs("build", card)[0]["note"] == "Stop."


def test_the_card_is_moved_away(build: FakeKaban, folder: Folder) -> None:
    program = started(folder)
    card = build.card_in("build", "work")
    start = start_of(folder, card)
    wait_for(lambda: build.runs("build", card)[0]["state"] == "running")
    build.move("build", card, "todo")
    moved = time.time()
    signals = wait_for(lambda: folder.standin.signals(start["pid"]), timeout=5)
    assert signals[0][1] - moved <= 1 + 2
    program.wait_line("move.skipped", card=card, reason="card-moved")
    quiet(1)
    assert build.card_lane("build", card) == "todo"
    run = build.runs("build", card)[0]
    assert (run["state"], run["end_reason"]) == ("failed", "card-moved")


def test_an_agent_that_exits_after_reporting(build: FakeKaban, folder: Folder) -> None:
    started(folder, plan="report:done;sleep:1;exit:0", timing={"exit_grace": 3})
    card = build.card_in("build", "work")
    start = start_of(folder, card)
    wait_for(lambda: build.card_lane("build", card) == "review", timeout=6)
    assert folder.standin.signals(start["pid"]) == []


def test_the_move_waits_for_the_command(build: FakeKaban, folder: Folder) -> None:
    started(folder, plan="report:done;sleep:2;exit:0", timing={"exit_grace": 3})
    card = build.card_in("build", "work")
    ended(build, card)
    quiet(1)
    assert build.card_lane("build", card) == "work"
    wait_for(lambda: build.card_lane("build", card) == "review", timeout=4)


def test_what_the_command_gets(build: FakeKaban, folder: Folder) -> None:
    arguments = ["a b", "$HOME", "x;echo y", "*", ""]
    placeholders = ["{board}", "--card={card}", "{run}", "{lane}", "{run_dir}"]
    placeholders += ["{skill_file}", "{{card}}"]
    command = [str(folder.standin.path), *arguments, *placeholders]
    env = {
        "KABAN_TOKEN_FILE": "/nowhere",
        "KABAN_PORT": "1",
        "KABAN_NO_CONFIG": "0",
        "CHECK_MARK": "kept",
        "SSH_AUTH_SOCK": "/tmp/agent.sock",
        "CLOUD_SECRET_ACCESS_KEY": "made-up-secret",
        "LC_CTYPE": "C",
        "LANG": "C",
        "USER": "someone",
    }
    folder.config(
        plan="report:done;exit:0",
        profile={
            "command": command,
            "inherit_env": ["CHECK_MARK", "NOT_SET_ANYWHERE"],
            "env": {
                "STANDIN_DIR": str(folder.standin.record),
                "STANDIN_PLAN": "report:done;exit:0",
                "HARNESS_MODE": "test",
            },
        },
    )
    program = folder.run(env=env)
    program.wait_line("sweep.finished")
    card = build.card_in("build", "work", ai_budget_usd=2.5)
    start = start_of(folder, card)
    run_dir = start["env"]["KABAN_RUN_DIR"]
    skill_file = start["env"]["KABAN_SKILL_FILE"]
    assert start["argv"][1:] == [
        *arguments,
        "build",
        f"--card={card}",
        "r1",
        "work",
        run_dir,
        skill_file,
        "{card}",
    ]
    found = start["env"]
    assert found["CHECK_MARK"] == "kept" and found["HARNESS_MODE"] == "test"
    assert found["PATH"] == os.environ["PATH"]
    own = {**os.environ, **env}
    passed_on = {"PATH", "HOME", "USER", "LOGNAME", "SHELL", "LANG", "TMPDIR", "TERM"}
    inherited = {n for n in own if n in passed_on or n.startswith("LC_")}
    kaban = {
        "KABAN_URL",
        "KABAN_BOARD",
        "KABAN_CARD",
        "KABAN_RUN",
        "KABAN_LANE",
        "KABAN_LANE_REVISION",
        "KABAN_RUNNER",
        "KABAN_ACTOR",
        "KABAN_NO_CONFIG",
        "KABAN_SKILL",
        "KABAN_SKILL_FILE",
        "KABAN_RUN_DIR",
        "KABAN_BUDGET_USD",
    }
    profile_env = {"STANDIN_DIR", "STANDIN_PLAN", "HARNESS_MODE", "CHECK_MARK"}
    # macOS adds this one to every process it starts; it is not the dispatcher's.
    names = set(found) - {"__CF_USER_TEXT_ENCODING"}
    assert names == inherited | kaban | profile_env
    expected = {
        "KABAN_URL": build.url,
        "KABAN_BOARD": "build",
        "KABAN_CARD": card,
        "KABAN_RUN": "r1",
        "KABAN_LANE": "work",
        "KABAN_LANE_REVISION": "2",
        "KABAN_RUNNER": "stand-in",
        "KABAN_ACTOR": "agent:stand-in",
        "KABAN_NO_CONFIG": "1",
        "KABAN_SKILL": "do-work",
        "KABAN_BUDGET_USD": "2.5",
    }
    assert {name: found[name] for name in expected} == expected
    run = build.runs("build", card)[0]
    stamp = run["claimed"].replace("-", "").replace(":", "")
    assert run_dir == str(
        folder.path / "state" / "runs" / "build" / card / f"r1-{stamp}"
    )
    assert skill_file == str(Path(run_dir) / "skill.md")
    assert start["cwd"] == os.path.realpath(run_dir)
    assert start["stdin"] == ""
    assert start["pgid"] == start["pid"] != os.getpgid(program.pid)
    files = start["files"]
    assert (
        '"id": "r1"' in files["run.json"] and '"state": "claimed"' in files["run.json"]
    )
    assert f'"id": "{card}"' in files["card.json"] and '"body"' in files["card.json"]
    assert files["skill.md"] == "Do the work.\n"
    wait_for(lambda: build.card_lane("build", card) == "review")
    assert stat.S_IMODE(Path(run_dir).stat().st_mode) == 0o700
    line = program.wait_line("run.claimed", card=card)
    assert started_within(start["time"], line["at"], 2)


def line_time(at: str) -> float:
    from datetime import datetime

    return datetime.strptime(at, "%Y-%m-%dT%H:%M:%S.%f%z").timestamp()


def started_within(started_at: float, claimed_at: str, seconds: float) -> bool:
    from datetime import datetime

    claimed = datetime.strptime(claimed_at, "%Y-%m-%dT%H:%M:%S.%f%z").timestamp()
    return 0 <= started_at - claimed <= seconds


def test_a_lane_without_a_skill_defaults_to_slug(
    kaban: FakeKaban, folder: Folder
) -> None:
    kaban.create_board("build", workflow_w(lane_work={"skill": None}))
    (folder.path / "skills" / "work.md").write_text("Default slug skill.\n")
    (folder.path / "work-area").mkdir()
    started(folder, plan="report:done;exit:0", profile={"workdir": "work-area"})
    card = kaban.card_in("build", "work")
    start = start_of(folder, card)
    assert start["env"]["KABAN_SKILL"] == "work"
    assert "KABAN_BUDGET_USD" not in start["env"]
    assert start["skill_file_exists"]
    assert start["files"]["skill.md"] == "Default slug skill.\n"
    assert start["cwd"] == os.path.realpath(folder.path / "work-area")
    assert kaban.runs("build", card)[0]["skill"] is None


def test_outside_text_routes_to_locked_down_claude_profile(
    kaban: FakeKaban, folder: Folder
) -> None:
    kaban.create_board("build", workflow_w(lane_work={"skill": None, "runner": None}))
    (folder.path / "skills" / "work.md").write_text("Work safely.\n")
    brain = folder.path / "org-brain"
    brain.mkdir()
    repo = folder.path / "repos" / "org" / "demo"
    repo.mkdir(parents=True)
    for args in (
        ["init", "-b", "main"],
        ["config", "user.email", "test@example.com"],
        ["config", "user.name", "Test"],
    ):
        subprocess.run(["git", *args], cwd=repo, check=True, stdout=subprocess.DEVNULL)
    (repo / "README.md").write_text("demo\n")
    subprocess.run(["git", "add", "README.md"], cwd=repo, check=True)
    subprocess.run(
        ["git", "commit", "-m", "init"], cwd=repo, check=True, stdout=subprocess.DEVNULL
    )

    records = folder.path / "fake-claude-records"
    records.mkdir()
    fake_claude = folder.path / "fake-claude"
    fake_claude.write_text(
        f"#!{sys.executable}\n"
        "import json, os, sys\n"
        "from pathlib import Path\n"
        "rec = Path(os.environ['FAKE_RECORD']) / f\"{os.environ['KABAN_CARD']}.json\"\n"
        "rec.write_text(json.dumps({\n"
        "    'argv': sys.argv[1:],\n"
        "    'cwd': os.getcwd(),\n"
        "    'runner': os.environ['KABAN_RUNNER'],\n"
        "}))\n"
        "print(json.dumps({'type': 'result', 'subtype': 'success', 'is_error': False, "
        "'total_cost_usd': 0.01, 'result': 'Completed.'}))\n"
    )
    fake_claude.chmod(0o755)

    cfg = folder.path / "shared.toml"
    cfg.write_text(
        f'url = "{kaban.url}"\n'
        f'org_brain = "{brain}"\n'
        f'repos_dir = "{folder.path / "repos"}"\n'
        f'skills = ["{folder.path / "skills"}"]\n'
        f'state_dir = "{folder.path / "state"}"\n'
        "[timing]\n"
        "sweep_interval = 1\n"
        "start_timeout = 5\n"
        "[agents]\n"
        'harness = "claude"\n'
        f'command = ["{fake_claude}"]\n'
        "yolo = true\n"
        f'env = {{ FAKE_RECORD = "{records}" }}\n'
    )
    program = folder.run(config=cfg)
    program.wait_line("sweep.finished", timeout=5)

    normal = kaban.card_in("build", "work", repo="demo")
    slack = kaban.card_in("build", "work", repo="demo", type="slack-amy")
    wait_for(lambda: kaban.card_lane("build", normal) == "review", timeout=8)
    wait_for(lambda: kaban.card_lane("build", slack) == "review", timeout=8)

    normal_rec = json.loads((records / f"{normal}.json").read_text())
    slack_rec = json.loads((records / f"{slack}.json").read_text())

    assert normal_rec["runner"] == "default"
    assert "--dangerously-skip-permissions" in normal_rec["argv"]
    assert "--permission-mode" not in normal_rec["argv"]
    assert Path(normal_rec["cwd"]).is_relative_to(folder.path / "state" / "worktrees")

    assert slack_rec["runner"] == "outside-text"
    assert "--dangerously-skip-permissions" not in slack_rec["argv"]
    idx_mode = slack_rec["argv"].index("--permission-mode")
    assert slack_rec["argv"][idx_mode + 1] == "dontAsk"
    idx_tools = slack_rec["argv"].index("--allowedTools")
    assert slack_rec["argv"][idx_tools + 1] == (
        "Read,Write,Edit,Glob,Grep,Bash(kaban *),mcp__slack__*"
    )
    assert slack_rec["cwd"] == os.path.realpath(brain)


def test_outside_text_pauses_unenforced_adapter_without_starting_harness(
    kaban: FakeKaban, folder: Folder
) -> None:
    kaban.create_board("build", workflow_w(lane_work={"skill": None, "runner": None}))
    (folder.path / "skills" / "work.md").write_text("Work.\n")
    brain = folder.path / "org-brain"
    brain.mkdir()
    records = folder.path / "fake-agy-records"
    records.mkdir()
    fake_agy = folder.path / "fake-agy"
    fake_agy.write_text(
        f"#!{sys.executable}\n"
        "import json, os, sys\n"
        "from pathlib import Path\n"
        "rec = Path(os.environ['FAKE_RECORD']) / f\"{os.environ['KABAN_CARD']}.json\"\n"
        "rec.write_text(json.dumps({\n"
        "    'argv': sys.argv[1:], 'runner': os.environ['KABAN_RUNNER']\n"
        "}))\n"
        "print(json.dumps({'event': 'init', 'conversation_id': 'c1'}), flush=True)\n"
        "print(json.dumps({'event': 'result', 'result': {'conversation_id': 'c1', "
        "'status': 'SUCCESS', 'response': 'Done.', 'duration_seconds': 0.1, "
        "'num_turns': 1, 'usage': {}}}), flush=True)\n"
    )
    fake_agy.chmod(0o755)

    cfg = folder.path / "shared-agy.toml"
    cfg.write_text(
        f'url = "{kaban.url}"\n'
        f'org_brain = "{brain}"\n'
        f'skills = ["{folder.path / "skills"}"]\n'
        f'state_dir = "{folder.path / "state"}"\n'
        "[timing]\n"
        "sweep_interval = 1\n"
        "start_timeout = 5\n"
        "[agents]\n"
        'harness = "agy"\n'
        f'command = ["{fake_agy}"]\n'
        "yolo = true\n"
        f'env = {{ FAKE_RECORD = "{records}" }}\n'
    )
    program = folder.run(config=cfg)
    program.wait_line("sweep.finished", timeout=5)

    outside = kaban.card_in("build", "work", source="mailto:sender@example.com")
    duty = kaban.card_in(
        "build",
        "work",
        type="duty:morning",
        source="https://calendar.example.com/events/1",
    )
    wait_for(lambda: kaban.card_lane("build", outside) == "asked", timeout=8)
    wait_for(lambda: kaban.card_lane("build", duty) == "review", timeout=8)

    outside_run = kaban.runs("build", outside)[0]
    assert outside_run["state"] == "needs-input"
    assert outside_run["question"] is not None
    assert "antigravity" in outside_run["question"]
    assert "outside-text" in outside_run["note"]
    # Harness was never launched for the outside-text card.
    assert not (records / f"{outside}.json").exists()

    # Duty card with external source still ran normally under default with yolo.
    duty_rec = json.loads((records / f"{duty}.json").read_text())
    assert duty_rec["runner"] == "default"
    assert "--dangerously-skip-permissions" in duty_rec["argv"]
