"""Started commands: process group, output file and cap, signals, exit info."""

import asyncio
import io
import json
import os
import sys
import time
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Any

from kaban_dispatcher.adapters.command import CommandAdapter, CommandHandle
from kaban_dispatcher.log import Log
from kaban_dispatcher.process import Process, _copy_stdout_and_sink, _OutputSink
from kaban_dispatcher.rundir import create_run_dir
from tests.conftest import Standin, group_alive
from tests.test_adapter import context, profile


def started(
    tmp_path: Path, plan: str, limit: int = 1024
) -> tuple[Standin, Path, io.StringIO, Callable[[], Awaitable[CommandHandle]]]:
    standin = Standin(tmp_path)
    run_dir = tmp_path / "run"
    create_run_dir(tmp_path, run_dir, {"id": "r1"}, {"id": "task-0007"}, b"")
    env = {"STANDIN_DIR": str(standin.record), "STANDIN_PLAN": plan}
    stream = io.StringIO()
    adapter = CommandAdapter(Log(stream), tmp_path, dict(os.environ))
    command = (str(standin.path), "{card}", "{run}")
    ctx = context(
        run_dir, profile=profile(command=command, env=env, output_limit=limit)
    )

    async def start() -> CommandHandle:
        return await adapter.start(ctx)

    return standin, run_dir, stream, start


def record(standin: Standin) -> dict[str, Any]:
    deadline = time.monotonic() + 5
    while not standin.starts():
        assert time.monotonic() < deadline
        time.sleep(0.02)
    return standin.starts()[0]


def test_group_and_both_outputs(tmp_path: Path) -> None:
    standin, run_dir, stream, start = started(tmp_path, "out:out-line;err:err-line")

    async def main() -> None:
        handle = await start()
        info = await handle.wait()
        assert info.exit_status == 0 and info.signal is None
        found = record(standin)
        assert found["pgid"] == found["pid"] == handle.pid
        assert found["pgid"] != os.getpgid(0)

    asyncio.run(main())
    output = (run_dir / "output.log").read_text()
    assert "out-line\n" in output and "err-line\n" in output
    line = json.loads(stream.getvalue().splitlines()[0])
    assert line["event"] == "command.started"
    assert line["command"][1:] == ["task-0007", "r1"]


def test_a_flood_is_capped_without_holding_the_command_up(tmp_path: Path) -> None:
    _standin, run_dir, stream, start = started(tmp_path, "flood:100000")

    async def main() -> float:
        handle = await start()
        info = await asyncio.wait_for(handle.wait(), 5)
        assert info.exit_status == 0
        return info.seconds

    assert asyncio.run(main()) < 3
    data = (run_dir / "output.log").read_bytes()
    assert (
        data == b"x" * 1024 + b"\n[kaban-dispatcher: output truncated at 1024 bytes]\n"
    )
    assert '"output.truncated"' in stream.getvalue()


def test_output_cut_after_a_line_feed(tmp_path: Path) -> None:
    from kaban_dispatcher.process import copy_output

    read_fd, write_fd = os.pipe()
    os.write(write_fd, b"x" * 1023 + b"\n" + b"y" * 5000)
    os.close(write_fd)
    output = tmp_path / "output.log"
    output.write_bytes(b"")
    copy_output(read_fd, output, 1024, lambda: None)
    marker = b"[kaban-dispatcher: output truncated at 1024 bytes]\n"
    assert output.read_bytes() == b"x" * 1023 + b"\n" + marker


def test_term_then_kill_for_a_command_that_ignores_term(tmp_path: Path) -> None:
    standin, _run_dir, _stream, start = started(tmp_path, "ignore-term;child;sleep")

    async def main() -> None:
        handle = await start()
        pid = int(record(standin)["pid"])
        child_file = standin.record / f"child-{pid}.txt"
        while not child_file.exists():
            await asyncio.sleep(0.02)
        child = int(child_file.read_text())
        await asyncio.sleep(0.3)
        await handle.terminate()
        await asyncio.sleep(0.5)
        assert handle.alive()
        assert [name for name, _ in standin.signals(pid)] == ["SIGTERM"]
        await handle.kill()
        info = await asyncio.wait_for(handle.wait(), 5)
        assert info.signal == "SIGKILL" and info.exit_status is None
        deadline = time.monotonic() + 2
        while group_alive(pid) and time.monotonic() < deadline:
            await asyncio.sleep(0.02)
        assert not group_alive(pid)
        try:
            os.kill(child, 0)
        except ProcessLookupError:
            return
        raise AssertionError("the child is still running")

    asyncio.run(main())


def test_a_signal_exit_is_named(tmp_path: Path) -> None:
    _standin, _run_dir, _stream, start = started(tmp_path, "kill-self:SIGKILL")

    async def main() -> None:
        handle = await start()
        info = await asyncio.wait_for(handle.wait(), 5)
        assert info.signal == "SIGKILL"

    asyncio.run(main())


def test_on_stdout_line_survives_truncation_and_oversized_line(tmp_path: Path) -> None:
    script = tmp_path / "emit.py"
    script.write_text(
        "import json, sys\n"
        "for i in range(60):\n"
        '    print(json.dumps({"event": "step_update", "i": i, "p": "x" * 60}), '
        "flush=True)\n"
        'print(\'{"event":"result","result":{"status":"SUCCESS"}}\', flush=True)\n'
    )
    output_log = tmp_path / "output.log"
    output_log.write_bytes(b"")
    stdout_file = tmp_path / "stdout.ndjson"
    truncated = [False]
    lines: list[bytes] = []

    async def main() -> None:
        proc = await Process.start(
            [sys.executable, str(script)],
            tmp_path,
            dict(os.environ),
            output_log,
            output_limit=512,
            on_truncated=lambda: truncated.__setitem__(0, True),
            stdout_file=stdout_file,
            stdout_limit=512,
            on_stdout_line=lines.append,
        )
        info = await asyncio.wait_for(proc.wait(), 5)
        await proc.wait_output(2.0)
        assert info.exit_status == 0

    asyncio.run(main())
    assert truncated[0] is True
    assert len(stdout_file.read_bytes()) == 512
    assert len(lines) == 61
    assert lines[-1] == b'{"event":"result","result":{"status":"SUCCESS"}}'

    # Oversized line is discarded safely; later lines and EOF line still arrive.
    read_fd, write_fd = os.pipe()
    payload = b"ok-1\n" + (b"z" * 200) + b"\nok-2\nfinal-no-nl"
    os.write(write_fd, payload)
    os.close(write_fd)
    sink_file = tmp_path / "sink.log"
    sink_file.write_bytes(b"")
    seen: list[bytes] = []
    _copy_stdout_and_sink(
        read_fd,
        None,
        0,
        _OutputSink(sink_file, 1024, lambda: None),
        on_stdout_line=seen.append,
        max_line=64,
    )
    assert seen == [b"ok-1", b"ok-2", b"final-no-nl"]
