"""The decisions of the second code review: leftovers at any sweep, the records,
refused reads, files checked as opened, private folders, the start's window."""

import asyncio
import contextlib
import os
import signal
import stat
import subprocess
import time
from pathlib import Path
from typing import Any

import pytest

from kaban_dispatcher.api import KabanApi
from kaban_dispatcher.config import ConfigError, load_config
from kaban_dispatcher.errors import Refused, Transient
from kaban_dispatcher.process import Process
from tests.conftest import Folder, group_alive, make_token, wait_for
from tests.fake_kaban import FakeKaban, Request, Respond
from tests.test_api import run as run_async
from tests.test_config import base, write
from tests.test_dispatch import quiet, started
from tests.test_review_round import record_of
from tests.test_stop import running


def killed_with_its_command(
    build: FakeKaban, folder: Folder, plan: str = "sleep"
) -> Any:
    program = started(folder, plan=plan)
    card, start = running(build, folder, program)
    wait_for(record_of(folder, card).exists)
    program.signal(signal.SIGKILL)
    program.wait(timeout=5)
    return card, start


# -- 1. the leftover check at any sweep ----------------------------------------


def test_the_old_command_is_ended_at_a_later_sweep(
    build: FakeKaban, folder: Folder
) -> None:
    card, start = killed_with_its_command(build, folder)
    refused: list[Request] = []

    def hook(request: Request) -> Respond | None:
        if request.path == "/api/v1/boards/build/cards" and not refused:
            refused.append(request)
            return Respond(503, {"error": "busy"})
        return None

    build.hook = hook
    again = folder.run(name="again")
    signals = wait_for(lambda: folder.standin.signals(start["pid"]), timeout=1 + 5)
    assert signals[0][0] == "SIGTERM"
    wait_for(lambda: not group_alive(start["pgid"]), timeout=5)
    wait_for(lambda: build.runs("build", card)[0]["state"] == "failed", timeout=5)
    note = build.runs("build", card)[0]["note"]
    assert "restarted" in note or "lost track" in note
    assert again.events("sweep.failed")
    (line,) = again.events("command.stopping", card=card)
    assert line["reason"] == "lost" and line["pid"] == start["pgid"]
    assert not record_of(folder, card).exists()


def test_the_old_command_is_ended_though_its_folder_was_emptied(
    build: FakeKaban, folder: Folder
) -> None:
    card, start = killed_with_its_command(build, folder, plan="wipe-cwd;sleep")
    assert not (Path(start["env"]["KABAN_RUN_DIR"]) / "run.json").exists()
    folder.run(name="again")
    signals = wait_for(lambda: folder.standin.signals(start["pid"]), timeout=5)
    assert signals[0][0] == "SIGTERM"
    wait_for(lambda: not group_alive(start["pgid"]), timeout=5)
    wait_for(lambda: build.runs("build", card)[0]["state"] == "failed", timeout=5)
    assert "restarted" in build.runs("build", card)[0]["note"]


# -- 2. the record -------------------------------------------------------------


def test_the_record_is_removed_when_the_run_is_handled(
    build: FakeKaban, folder: Folder
) -> None:
    started(folder, plan="report:done;sleep:0.5;exit:0")
    card = build.card_in("build", "work")
    wait_for(record_of(folder, card).exists)
    wait_for(lambda: build.card_lane("build", card) == "review")
    wait_for(lambda: not record_of(folder, card).exists(), timeout=2)


def test_a_record_that_cannot_be_written(build: FakeKaban, folder: Folder) -> None:
    (folder.path / "state").mkdir(mode=0o700)
    (folder.path / "state" / "processes").write_text("not a folder")
    program = started(folder)
    card, start = running(build, folder, program)
    quiet(1)
    assert build.runs("build", card)[0]["state"] == "running"
    assert len(folder.standin.starts()) == 1
    assert folder.standin.signals(start["pid"]) == []
    (line,) = program.events("command.record-failed", card=card)
    assert line["level"] == "warn"


def test_a_link_in_place_of_the_record_is_not_followed(
    build: FakeKaban, folder: Folder
) -> None:
    card, start = killed_with_its_command(build, folder)
    os.killpg(start["pgid"], signal.SIGKILL)
    other_dir = folder.path / "elsewhere"
    other_dir.mkdir()
    record = record_of(folder, card)
    (other_dir / "fake.json").write_text(record.read_text())
    record.unlink()
    record.symlink_to(other_dir / "fake.json")
    again = folder.run(name="again")
    wait_for(lambda: build.runs("build", card)[0]["state"] == "failed", timeout=5)
    assert again.events("command.stopping") == []


# -- 3. the race the scenario corrects -----------------------------------------
# (tests/test_outcomes.py: test_owner_and_dispatcher_end_the_same_run)

# -- 4. a group whose first process has exited ------------------------------------


def test_a_child_left_in_the_group_while_no_dispatcher_ran(
    build: FakeKaban, folder: Folder
) -> None:
    card, start = killed_with_its_command(build, folder, plan="child;usr1-exit;sleep")
    child_file = folder.standin.record / f"child-{start['pid']}.txt"
    wait_for(lambda: child_file.exists() and child_file.read_text() != "")
    child = int(child_file.read_text())
    os.kill(start["pid"], signal.SIGUSR1)

    def leader_gone() -> bool:
        try:
            os.kill(start["pid"], 0)
        except ProcessLookupError:
            return True
        return False

    wait_for(leader_gone, timeout=5)
    assert group_alive(start["pgid"])
    folder.run(name="again")
    wait_for(lambda: not group_alive(start["pgid"]), timeout=5)
    with pytest.raises(ProcessLookupError):
        os.kill(child, 0)
    wait_for(lambda: build.runs("build", card)[0]["state"] == "failed", timeout=5)
    assert "restarted" in build.runs("build", card)[0]["note"]


# -- 5. nothing escapes between the start and the record ----------------------------


def test_a_cancelled_start_ends_the_process(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    spawned: list[asyncio.subprocess.Process] = []
    cancelled: list[int] = []
    original = asyncio.create_subprocess_exec

    async def spawn(*args: Any, **kwargs: Any) -> asyncio.subprocess.Process:
        proc = await original(*args, **kwargs)
        spawned.append(proc)
        return proc

    monkeypatch.setattr(asyncio, "create_subprocess_exec", spawn)
    output = tmp_path / "output.log"
    output.write_bytes(b"")

    async def main() -> None:
        task = asyncio.ensure_future(
            Process.start(
                ["sleep", "30"],
                tmp_path,
                dict(os.environ),
                output,
                1024,
                print,
                on_cancelled=cancelled.append,
            )
        )
        await asyncio.sleep(0)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert spawned, "the process was started"
        await asyncio.wait_for(spawned[0].wait(), 5)
        assert cancelled == [spawned[0].pid]  # the line command.start-cancelled

    try:
        asyncio.run(main())
        assert not group_alive(spawned[0].pid)
    finally:
        for proc in spawned:
            with contextlib.suppress(ProcessLookupError, PermissionError):
                os.killpg(proc.pid, signal.SIGKILL)


def test_an_error_while_recording_ends_the_process(tmp_path: Path) -> None:
    seen: list[int] = []
    output = tmp_path / "output.log"
    output.write_bytes(b"")

    def broken(pid: int) -> None:
        seen.append(pid)
        raise RuntimeError("cannot record")

    async def main() -> None:
        with pytest.raises(RuntimeError):
            await Process.start(
                ["sleep", "30"], tmp_path, dict(os.environ), output, 1024, print, broken
            )

    try:
        asyncio.run(main())
        deadline = time.monotonic() + 5
        while group_alive(seen[0]) and time.monotonic() < deadline:
            time.sleep(0.05)
        assert not group_alive(seen[0])
    finally:
        for pid in seen:
            with contextlib.suppress(ProcessLookupError, PermissionError):
                os.killpg(pid, signal.SIGKILL)


# -- 6. a refused read --------------------------------------------------------------


@pytest.mark.parametrize("status", [408, 429, 500, 503])
def test_passing_trouble_statuses(kaban: FakeKaban, status: int) -> None:
    kaban.hook = lambda request: Respond(status, {"error": "later"})
    with pytest.raises(Transient):
        run_async(KabanApi(kaban.url, None, 2).boards())


@pytest.mark.parametrize("status", [400, 403, 409])
def test_refusals_are_not_passing_trouble(kaban: FakeKaban, status: int) -> None:
    kaban.hook = lambda request: Respond(status, {"error": "no"})
    with pytest.raises(Refused):
        run_async(KabanApi(kaban.url, None, 2).boards())


def test_the_card_read_after_the_claim_is_refused(
    build: FakeKaban, folder: Folder
) -> None:
    card_path: list[str] = []

    def hook(request: Request) -> Respond | None:
        if card_path and request.method == "GET" and request.path == card_path[0]:
            return Respond(403, {"error": "not allowed"})
        return None

    build.hook = hook
    program = started(folder)
    card = build.create_card("build")["id"]
    card_path.append(f"/api/v1/boards/build/cards/{card}")
    build.move("build", card, "work")
    wait_for(lambda: build.card_lane("build", card) == "broken", timeout=1 + 3)
    (run,) = build.runs("build", card)
    assert (run["state"], run["started"]) == ("failed", None)
    assert "refused a read" in run["note"] and "403" in run["note"]
    assert folder.standin.starts() == []
    assert len(program.events("request.failed", path=card_path[0], status=403)) == 1


def test_a_refused_card_list_moves_the_sweep_on(
    kaban: FakeKaban, folder: Folder
) -> None:
    kaban.create_board("aaa")
    kaban.create_board("build")

    def hook(request: Request) -> Respond | None:
        if request.path == "/api/v1/boards/aaa/cards":
            return Respond(400, {"error": "a card file is broken"})
        return None

    kaban.hook = hook
    card = kaban.card_in("build", "work")
    program = started(folder)
    wait_for(lambda: kaban.runs("build", card), timeout=3)
    assert program.events("request.failed", path="/api/v1/boards/aaa/cards", status=400)
    assert program.events("board.skipped") == []
    reads = len(kaban.seen("GET", "/api/v1/boards/aaa/cards"))
    quiet(2.2)
    assert len(kaban.seen("GET", "/api/v1/boards/aaa/cards")) > reads  # read afresh


# -- 7. files checked as opened -----------------------------------------------------


def test_a_folder_or_a_pipe_in_place_of_a_token_file(tmp_path: Path) -> None:
    (tmp_path / "d.token").mkdir(mode=0o700)
    os.mkfifo(tmp_path / "fifo.token", 0o600)
    messages = []
    for name in ("d.token", "fifo.token"):
        data = base(server={"token_file": name})
        began = time.monotonic()
        with pytest.raises(ConfigError) as caught:
            load_config(write(tmp_path, data))
        assert time.monotonic() - began < 2  # a named pipe does not hang the start
        assert caught.value.key == "server.token_file"
        assert str(tmp_path / name) in caught.value.message
        messages.append(caught.value.message.replace(str(tmp_path / name), "<path>"))
    assert messages[0] == messages[1]


def test_the_file_checked_is_the_file_read(tmp_path: Path) -> None:
    token = tmp_path / "d.token"
    token.write_text(make_token())
    token.chmod(0o644)
    with pytest.raises(ConfigError) as caught:
        load_config(write(tmp_path, base(server={"token_file": "d.token"})))
    assert "group or others" in caught.value.message


# -- 8. private folders under the state directory -------------------------------------


def test_folders_under_the_state_directory_are_private(
    build: FakeKaban, folder: Folder
) -> None:
    folder.config()
    program = folder.run(umask=0o022)
    program.wait_line("sweep.finished")
    card = build.card_in("build", "work")
    wait_for(lambda: folder.standin.start_of(card))
    wait_for(record_of(folder, card).exists)
    state = folder.path / "state"
    for path in (
        state,
        state / "runs",
        state / "runs" / "build",
        state / "runs" / "build" / card,
        state / "processes",
    ):
        assert stat.S_IMODE(path.stat().st_mode) == 0o700, path


# -- the third review: records left from an earlier life ---------------------------


def test_a_command_whose_run_the_owner_ended_meanwhile(
    build: FakeKaban, folder: Folder
) -> None:
    card, start = killed_with_its_command(build, folder)
    build.report("build", card, "r1", "failed", actor="owner", note="Stop.")
    again = folder.run(name="again")
    signals = wait_for(lambda: folder.standin.signals(start["pid"]), timeout=5)
    assert signals[0][0] == "SIGTERM"
    wait_for(lambda: not group_alive(start["pgid"]), timeout=5)
    wait_for(lambda: not record_of(folder, card).exists(), timeout=3)
    run = build.runs("build", card)[0]
    assert (run["note"], run["ended_by"]) == ("Stop.", "owner")
    line = again.wait_line("command.stopping", card=card)
    assert line["reason"] == "restarted"


def test_a_command_that_reported_and_kept_running(
    build: FakeKaban, folder: Folder
) -> None:
    program = started(folder, plan="report:done;sleep", timing={"exit_grace": 30})
    card = build.card_in("build", "work")
    wait_for(lambda: [r for r in build.runs("build", card) if r["state"] == "done"])
    start = wait_for(lambda: folder.standin.start_of(card))
    wait_for(record_of(folder, card).exists)
    assert build.card_lane("build", card) == "work"
    program.signal(signal.SIGKILL)
    program.wait(timeout=5)
    folder.run(name="again")
    signals = wait_for(lambda: folder.standin.signals(start["pid"]), timeout=5)
    assert signals[0][0] == "SIGTERM"
    wait_for(lambda: not group_alive(start["pgid"]), timeout=5)
    wait_for(lambda: build.card_lane("build", card) == "review", timeout=5)
    assert not record_of(folder, card).exists()
    run = build.runs("build", card)[0]
    assert (run["state"], run["ended_by"]) == ("done", "agent:stand-in")


def own_claimed_run(build: FakeKaban) -> str:
    card: str = build.card_in("build", "work")
    build.claim("build", card, actor="dispatcher")
    return card


def write_record(folder: Folder, card: str, pgid: int, start_time: float) -> Path:
    import json

    record = record_of(folder, card)
    record.parent.mkdir(parents=True, exist_ok=True)
    data = {
        "board": "build",
        "card": card,
        "run": "r1",
        "pgid": pgid,
        "start_time": start_time,
        "max_seconds": 21,
    }
    record.write_text(json.dumps(data))
    return record


def test_a_group_whose_members_started_too_late_is_left_alone(
    build: FakeKaban, folder: Folder
) -> None:
    from kaban_dispatcher.process import group_start_times

    card = own_claimed_run(build)
    leader = subprocess.Popen(
        ["/bin/sh", "-c", "sleep 30 >/dev/null 2>&1 & echo $!"],
        stdout=subprocess.PIPE,
        text=True,
        start_new_session=True,
    )
    member = int(leader.communicate(timeout=5)[0])
    try:
        (member_start,) = group_start_times(leader.pid)
        record = write_record(folder, card, leader.pid, member_start - 86_400)
        program = started(folder)
        wait_for(lambda: build.runs("build", card)[0]["state"] == "failed", timeout=5)
        os.kill(member, 0)  # still running, and it got no signal
        assert not record.exists()
        (line,) = program.events("command.record-dropped")
        assert line["reason"] == "no-match"
        assert "restarted" in build.runs("build", card)[0]["note"]
    finally:
        with contextlib.suppress(ProcessLookupError):
            os.killpg(leader.pid, signal.SIGKILL)


def test_a_record_naming_the_group_the_dispatcher_runs_in(
    build: FakeKaban, folder: Folder
) -> None:
    from kaban_dispatcher.process import start_time

    card = own_claimed_run(build)
    own_start = start_time(os.getpid())
    assert own_start is not None
    record = write_record(folder, card, os.getpgrp(), own_start)
    program = started(folder)
    wait_for(lambda: build.runs("build", card)[0]["state"] == "failed", timeout=5)
    assert not record.exists()
    (line,) = program.events("command.record-dropped")
    assert line["reason"] == "invalid"
    assert program.events("command.stopping") == []
    assert program.proc.poll() is None
    assert "restarted" in build.runs("build", card)[0]["note"]


def test_a_refused_catch_up_read_is_logged_once(
    build: FakeKaban, folder: Folder
) -> None:
    card = build.card_in("build", "work")
    build.claim("build", card, actor="dispatcher", reporter="agent:stand-in")
    build.report("build", card, "r1", "done", actor="agent:stand-in")
    path = f"/api/v1/boards/build/cards/{card}/runs/r1"

    def hook(request: Request) -> Respond | None:
        if request.method == "GET" and request.path == path:
            return Respond(403, {"error": "not allowed"})
        return None

    build.hook = hook
    program = started(folder)
    wait_for(lambda: len(program.events("sweep.finished")) >= 4, timeout=7)
    lines = program.events("request.failed", path=path)
    assert [line["status"] for line in lines] == [403]
    assert len(build.seen("GET", path)) >= 3  # still tried at each sweep
    assert build.card_lane("build", card) == "work"
    assert program.proc.poll() is None
