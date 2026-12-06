"""The decisions of the code review: leftovers, given-up claims, refusals, the log."""

import json
import os
import signal
import stat
import subprocess
from pathlib import Path
from typing import Any

from kaban_dispatcher.api import connection
from tests.conftest import Folder, group_alive, make_token, wait_for
from tests.fake_kaban import DropAnswer, FakeKaban, Request, Respond, workflow_w
from tests.test_dispatch import quiet, started
from tests.test_held_run import ended
from tests.test_stop import running

# -- 1. a command left by a killed dispatcher ---------------------------------


def record_of(folder: Folder, card: str, run: str = "r1") -> Path:
    return folder.path / "state" / "processes" / f"build-{card}-{run}.json"


def test_the_process_is_recorded(build: FakeKaban, folder: Folder) -> None:
    program = started(folder)
    card, start = running(build, folder, program)
    record = record_of(folder, card)
    wait_for(record.exists)
    assert stat.S_IMODE(record.stat().st_mode) == 0o600
    assert not (Path(start["env"]["KABAN_RUN_DIR"]) / "process.json").exists()
    data = json.loads(record.read_text())
    assert data["pgid"] == start["pgid"]
    assert isinstance(data["start_time"], float)
    assert abs(data["start_time"] - start["time"]) < 2
    assert data["max_seconds"] == 21  # timeout 20 plus kill_grace 1
    assert (data["board"], data["card"], data["run"]) == ("build", card, "r1")


def test_the_old_command_is_ended_at_the_next_start(
    build: FakeKaban, folder: Folder
) -> None:
    program = started(folder)
    card, start = running(build, folder, program)
    wait_for(record_of(folder, card).exists)
    program.signal(signal.SIGKILL)
    program.wait(timeout=5)
    assert group_alive(start["pgid"])
    again = folder.run(name="again")
    signals = wait_for(lambda: folder.standin.signals(start["pid"]), timeout=5)
    assert signals[0][0] == "SIGTERM"
    wait_for(lambda: not group_alive(start["pgid"]), timeout=5)
    wait_for(lambda: build.card_lane("build", card) == "broken", timeout=5)
    run = build.runs("build", card)[0]
    assert run["state"] == "failed" and "restarted" in run["note"]
    lines = again.lines()
    events = [(line["event"], line.get("reason")) for line in lines if line["run"]]
    stopping = events.index(("command.stopping", "restarted"))
    assert stopping < events.index(("run.reported", "restarted"))
    line = again.wait_line("command.stopping", reason="restarted")
    assert line["pid"] == start["pgid"]
    assert len(build.runs("build", card)) == 1
    assert len(folder.standin.starts()) == 1


def test_a_reused_process_id_is_left_alone(build: FakeKaban, folder: Folder) -> None:
    program = started(folder)
    card, start = running(build, folder, program)
    record = record_of(folder, card)
    wait_for(record.exists)
    program.signal(signal.SIGKILL)
    program.wait(timeout=5)
    os.killpg(start["pgid"], signal.SIGKILL)
    other = subprocess.Popen(["sleep", "30"], start_new_session=True)
    try:
        data = json.loads(record.read_text())
        record.write_text(json.dumps({**data, "pgid": other.pid}))
        again = folder.run(name="again")
        wait_for(lambda: build.runs("build", card)[0]["state"] == "failed", timeout=5)
        quiet(1)
        assert other.poll() is None
        assert "restarted" in build.runs("build", card)[0]["note"]
        assert again.events("command.stopping") == []
    finally:
        other.kill()
        other.wait(timeout=5)


# -- 3. nothing secret in the started line --------------------------------------


def test_env_values_are_not_shown(build: FakeKaban, folder: Folder) -> None:
    program = started(
        folder,
        profile={
            "env": {
                "STANDIN_DIR": str(folder.standin.record),
                "STANDIN_PLAN": "sleep",
                "HARNESS_MODE": "plan-value-mark",
            },
            "inherit_env": ["CHECK_MARK"],
        },
    )
    settings = program.lines()[0]["settings"]["profiles"]["stand-in"]
    assert settings["env"]["HARNESS_MODE"] == "***"
    assert settings["inherit_env"] == ["CHECK_MARK"]
    assert "plan-value-mark" not in program.err_path.read_text()


def test_a_shared_configuration_file_is_refused(
    build: FakeKaban, folder: Folder
) -> None:
    # Without tokens: non-0600 permissions are accepted and the dispatcher starts.
    no_tok_path = folder.config()
    no_tok_path.chmod(0o620)
    ok_program = folder.run(name="notok")
    ok_program.wait_line("sweep.finished")
    ok_program.signal()
    assert ok_program.wait(timeout=5) == 0

    # With a token configured: non-0600 permissions are refused before requests.
    requests_before = len(build.requests)
    (folder.path / "d.token").write_text(make_token())
    path = folder.config(server={"url": build.url, "token_file": "d.token"})
    path.chmod(0o620)
    program = folder.run()
    assert program.wait(timeout=5) == 3
    (line,) = program.lines()
    assert line["event"] == "config.invalid" and str(path) in line["message"]
    assert len(build.requests) == requests_before


# -- 5. a claim given up -------------------------------------------------------


def claims_hook(build: FakeKaban, action: Any, times: int = 2) -> list[Request]:
    seen: list[Request] = []

    def hook(request: Request) -> Any:
        if request.method == "POST" and request.path.endswith("/runs"):
            seen.append(request)
            if len(seen) <= times:
                return action
        return None

    build.hook = hook
    return seen


def test_two_claims_answered_503_then_the_next_sweep_claims(
    build: FakeKaban, folder: Folder
) -> None:
    seen = claims_hook(build, Respond(503, {"error": "busy"}))
    program = started(folder, timing={"sweep_interval": 1.5})
    card = build.card_in("build", "work")
    wait_for(lambda: build.runs("build", card), timeout=1.5 + 3)
    quiet(0.5)
    assert len(seen) == 3
    (run,) = build.runs("build", card)
    assert run["claimed_by"] == "dispatcher"
    wait_for(lambda: len(folder.standin.starts()) == 1)
    (given_up,) = program.events("claim.given-up", card=card)
    assert (given_up["lane_revision"], given_up["level"]) == (2, "warn")
    assert program.wait_line("run.claimed", card=card)["adopted"] is False


def test_a_given_up_claim_the_server_recorded_is_adopted(
    build: FakeKaban, folder: Folder
) -> None:
    claims_hook(build, DropAnswer())
    program = started(folder, plan="report:done;exit:0", timing={"sweep_interval": 1.5})
    card = build.card_in("build", "work")
    wait_for(lambda: build.card_lane("build", card) == "review", timeout=1.5 + 4)
    (run,) = build.runs("build", card)
    assert run["state"] == "done" and "lost track" not in (run["note"] or "")
    assert len(folder.standin.starts()) == 1
    assert len(program.events("claim.given-up", card=card)) == 1
    assert program.wait_line("run.claimed", card=card)["adopted"] is True


# -- 6. a 409 on the outcome move ----------------------------------------------


def test_no_transition_allows_the_move(build: FakeKaban, folder: Folder) -> None:
    go = folder.path / "go"
    program = started(folder, plan=f"wait-file:{go};report:done;exit:0")
    card = build.card_in("build", "work")
    wait_for(lambda: folder.standin.start_of(card))
    only = [{"from": "work", "to": "asked", "by": ["owner", "dispatcher"]}]
    build.replace_workflow("build", workflow_w(transitions=only))
    go.write_text("")
    line = program.wait_line("move.refused", card=card, timeout=5)
    assert (line["level"], line["outcome"], line["to"]) == ("warn", "done", "review")
    assert (line["status"], line["reason"]) == (409, None)
    quiet(2)
    assert build.card_lane("build", card) == "work"
    assert len(build.seen("POST", f"/api/v1/boards/build/cards/{card}/move")) == 1
    assert program.events("move.skipped", card=card) == []


def test_a_runs_file_changed_by_hand(build: FakeKaban, folder: Folder) -> None:
    def hook(request: Request) -> Respond | None:
        if request.path.endswith("/move"):
            body = {
                "error": "the runs file was changed by hand",
                "reason": "file-changed",
            }
            return Respond(409, body)
        return None

    build.hook = hook
    program = started(folder, plan="report:done;exit:0")
    card = build.card_in("build", "work")
    line = program.wait_line("move.refused", card=card, timeout=5)
    assert (line["status"], line["reason"]) == (409, "file-changed")
    assert "changed by hand" in line["message"]
    assert build.card_lane("build", card) == "work"


# -- 7. an internal error in a held run ------------------------------------------


def test_an_internal_error_in_a_held_run(build: FakeKaban, folder: Folder) -> None:
    def hook(request: Request) -> Respond | None:
        if request.method == "POST" and request.path.endswith("/runs"):
            status, body = build.route(request)
            return Respond(status, {**body, "claimed": "not/a time"})
        return None

    build.hook = hook
    program = started(folder)
    card = build.card_in("build", "work")
    line = program.wait_line("run.internal-error", card=card, timeout=5)
    assert line["level"] == "error" and line["error_type"]
    wait_for(lambda: build.card_lane("build", card) == "broken", timeout=5)
    run = build.runs("build", card)[0]
    assert run["state"] == "failed" and "internal error" in run["note"]
    assert program.wait_line("run.reported", card=card)["reason"] == "internal-error"
    program.signal()
    assert program.wait() == 0
    for text in program.err_path.read_text().splitlines():
        json.loads(text)


# -- 8. a refused report ---------------------------------------------------------


def test_the_failed_report_is_refused(build: FakeKaban, folder: Folder) -> None:
    def hook(request: Request) -> Respond | None:
        body = request.body if isinstance(request.body, dict) else {}
        if request.path.endswith("/report") and body.get("state") == "failed":
            return Respond(403, {"error": "not allowed"})
        return None

    build.hook = hook
    program = started(folder, plan="exit:3")
    card = build.card_in("build", "work")
    program.wait_line("report.refused", card=card, timeout=5)
    quiet(3)
    reports = [
        r
        for r in build.seen("POST", f"/api/v1/boards/build/cards/{card}/runs/r1/report")
        if isinstance(r.body, dict) and r.body.get("state") == "failed"
    ]
    assert len(reports) == 1
    (line,) = program.events("report.refused", card=card)
    assert (line["level"], line["status"]) == ("warn", 403)
    assert build.card_lane("build", card) == "work"
    program.signal()
    assert program.wait() == 0
    assert program.events("run.unreported") == []


# -- 9. the log is ASCII -----------------------------------------------------------


def test_line_and_direction_characters_are_escaped(
    kaban: FakeKaban, folder: Folder
) -> None:
    skill = "do" + chr(0x2028) + "work" + chr(0x202E) + "x"
    kaban.create_board("build", workflow_w(lane_work={"skill": skill}))
    program = started(folder)
    card = kaban.card_in("build", "work")
    line = program.wait_line("card.skipped", card=card, reason="skill-missing")
    assert line["skill"] == skill
    program.signal()
    program.wait()
    data = program.err_path.read_bytes()
    assert all(byte == 0x0A or 0x20 <= byte <= 0x7E for byte in data)


# -- 10. only a 404 means a board is gone -----------------------------------------


def test_a_refused_workflow_read_is_passing_trouble(
    build: FakeKaban, folder: Folder
) -> None:
    seen: list[Request] = []

    def hook(request: Request) -> Respond | None:
        if request.path == "/api/v1/boards/build/workflow" and len(seen) < 2:
            seen.append(request)
            return Respond(403, {"error": "not allowed"})
        return None

    build.hook = hook
    folder.config(boards=["build"])
    program = folder.run()
    card = build.card_in("build", "work")
    wait_for(lambda: build.runs("build", card), timeout=1 + 4)
    line = program.wait_line(
        "request.failed", path="/api/v1/boards/build/workflow", status=403
    )
    assert line["level"] == "warn"
    assert program.events("board.skipped") == []
    assert program.events("board.dropped") == []


def test_a_comment_is_ignored_silently(build: FakeKaban, folder: Folder) -> None:
    program = started(folder)
    card = build.create_card("build")["id"]
    with build.lock:
        build.emit(
            {"kind": "card.commented", "board": "build", "card": card, "actor": "owner"}
        )
    quiet(2)
    assert [line for line in program.lines() if line["card"] == card] == []


# -- 11. a token to localhost goes to 127.0.0.1 ------------------------------------


def test_localhost_is_reached_at_127_0_0_1() -> None:
    assert connection("http://localhost:4555", 1).host == "127.0.0.1"
    assert connection("http://LOCALHOST:4555/", 1).host == "127.0.0.1"
    assert connection("https://localhost:4555", 1).host == "localhost"


def test_a_token_to_localhost(tmp_path: Path) -> None:
    token = make_token()
    kaban = FakeKaban(tokens={token: "dispatcher"}).start()
    kaban.create_board("build")
    folder = Folder(tmp_path / "F", kaban)
    try:
        (folder.path / "d.token").write_text(token)
        folder.config(
            server={"url": f"http://localhost:{kaban.port}", "token_file": "d.token"}
        )
        program = folder.run()
        program.wait_line("sweep.finished")
        card = kaban.card_in("build", "work")
        runs = wait_for(lambda: kaban.runs("build", card), timeout=3)
        assert runs[0]["claimed_by"] == "dispatcher"
    finally:
        folder.stop_all()
        kaban.stop()


# -- 12. a log file that cannot be written -----------------------------------------


def test_the_log_file_is_a_folder(build: FakeKaban, folder: Folder) -> None:
    (folder.path / "dispatcher.log").mkdir()
    folder.config(log_file="dispatcher.log")
    program = folder.run()
    program.wait_line("sweep.finished")
    card = build.card_in("build", "work")
    wait_for(lambda: build.runs("build", card), timeout=3)
    (line,) = program.events("log.file-failed")
    assert line["level"] == "error"
    assert str(folder.path / "dispatcher.log") in line["message"]
    assert line["path"] == str(folder.path / "dispatcher.log")
    events = [entry["event"] for entry in program.lines()]
    assert events.index("log.file-failed") < len(events) - 1
    assert program.proc.poll() is None


# -- 14. processes left behind by the command ---------------------------------------


def test_a_child_left_running_after_the_command_exits(
    build: FakeKaban, folder: Folder
) -> None:
    program = started(folder, plan="child;exit:3")
    card = build.card_in("build", "work")
    start = wait_for(lambda: folder.standin.start_of(card))
    child_file = folder.standin.record / f"child-{start['pid']}.txt"
    wait_for(lambda: child_file.exists() and child_file.read_text() != "")
    child = int(child_file.read_text())
    run = ended(build, card, timeout=1 + 4)
    assert "exit status 3" in run["note"]
    try:
        os.kill(child, 0)
        raise AssertionError("the child is still running")
    except ProcessLookupError:
        pass
    (line,) = program.events("command.group-ended", card=card)
    assert line["pid"] == start["pid"]


# -- 13. the development tools ------------------------------------------------------


def test_development_tool_ranges() -> None:
    import tomllib

    root = Path(__file__).parent.parent
    project = tomllib.loads((root / "pyproject.toml").read_text())
    assert sorted(project["dependency-groups"]["dev"]) == [
        "mypy>=2.4,<3",
        "pytest>=9.2,<10",
        "ruff>=0.17,<0.18",
    ]
    assert project["tool"]["uv"]["exclude-newer"] == "2026-11-13T00:00:00Z"


# -- the amended spec's further scenarios -------------------------------------------


def test_a_run_ended_by_a_failed_move_is_not_caught_up(
    build: FakeKaban, folder: Folder
) -> None:
    card = build.card_in("build", "work")
    build.claim("build", card, actor="dispatcher")
    with build.lock:
        state = build.boards["build"].cards[card]
        state["runs"][0].update(
            state="failed", end_reason="card-moved", ended_by="owner"
        )
        revision = state["revision"]
    program = started(folder)
    program.wait_line("move.skipped", card=card, reason="card-moved", timeout=5)
    quiet(1)
    assert build.card_lane("build", card) == "work"
    assert build.boards["build"].cards[card]["revision"] == revision
    assert folder.standin.starts() == []


def test_its_own_finished_run_is_skipped_once(kaban: FakeKaban, folder: Folder) -> None:
    kaban.create_board("build", workflow_w(outcomes={}))
    program = started(folder, plan="report:done;exit:0")
    card = kaban.card_in("build", "work")
    quiet(4)
    assert kaban.card_lane("build", card) == "work"
    assert len(kaban.runs("build", card)) == 1
    lines = program.events("card.skipped", card=card)
    assert [(line["lane_revision"], line["reason"]) for line in lines] == [
        (2, "has-run")
    ]


def test_the_lane_stopped_being_an_agent_lane(build: FakeKaban, folder: Folder) -> None:
    go = folder.path / "go"
    program = started(folder, plan=f"wait-file:{go};report:done;exit:0")
    card = build.card_in("build", "work")
    wait_for(lambda: folder.standin.start_of(card))
    gate = {"kind": "gate", "skill": None, "runner": None}
    build.replace_workflow("build", workflow_w(lane_work=gate, outcomes={}))
    go.write_text("")
    line = program.wait_line("move.skipped", card=card, timeout=5)
    assert (line["outcome"], line["reason"]) == ("done", "no-target")
    run = build.runs("build", card)[0]
    assert (run["state"], run["ended_by"]) == ("done", "agent:stand-in")
    assert build.card_lane("build", card) == "work"


def test_check_writes_to_the_log_file(build: FakeKaban, folder: Folder) -> None:
    folder.config(log_file="check.log")
    program = folder.run("--check")
    assert program.wait(timeout=10) == 0
    log = (folder.path / "check.log").read_text().splitlines()
    assert log == program.err_path.read_text().splitlines()
    assert not (folder.path / "state").exists()
