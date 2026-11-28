"""A started command: its own process group, its output file and its exit."""

import asyncio
import contextlib
import os
import signal
import threading
import time
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path

from kaban_dispatcher.adapters.base import ExitInfo

_CHUNK = 64 * 1024


def truncation_line(limit: int) -> bytes:
    return f"[kaban-dispatcher: output truncated at {limit} bytes]\n".encode()


def exit_info(returncode: int, seconds: float) -> ExitInfo:
    if returncode < 0:
        try:
            name = signal.Signals(-returncode).name
        except ValueError:
            name = f"SIG{-returncode}"
        return ExitInfo(exit_status=None, signal=name, seconds=seconds)
    return ExitInfo(exit_status=returncode, signal=None, seconds=seconds)


def copy_output(
    read_fd: int,
    output: Path,
    limit: int,
    on_truncated: Callable[[], None],
) -> None:
    """Copy the pipe to the output file up to `limit` bytes; drop the rest."""
    kept = 0
    truncated = False
    last = b"\n"
    with output.open("ab") as file:
        while True:
            try:
                chunk = os.read(read_fd, _CHUNK)
            except OSError:
                break
            if not chunk:
                break
            if truncated:
                continue
            room = limit - kept
            part = chunk[:room]
            if part:
                file.write(part)
                file.flush()
                kept += len(part)
                last = part[-1:]
            if len(chunk) > room:
                truncated = True
                file.write((b"" if last == b"\n" else b"\n") + truncation_line(limit))
                file.flush()
                on_truncated()
    os.close(read_fd)


class Process:
    """A command started as the leader of a new process group."""

    def __init__(self, proc: asyncio.subprocess.Process, started: float) -> None:
        self._proc = proc
        self._started = started
        self.pid: int = proc.pid
        self._output_done = threading.Event()

    @classmethod
    async def start(
        cls,
        argv: Sequence[str],
        cwd: Path,
        env: Mapping[str, str],
        output: Path,
        output_limit: int,
        on_truncated: Callable[[], None],
    ) -> Process:
        """Start the command; raise `OSError` when it cannot start."""
        read_fd, write_fd = os.pipe()
        try:
            proc = await asyncio.create_subprocess_exec(
                *argv,
                cwd=cwd,
                env=dict(env),
                stdin=asyncio.subprocess.DEVNULL,
                stdout=write_fd,
                stderr=write_fd,
                start_new_session=True,
            )
        except BaseException:
            os.close(read_fd)
            os.close(write_fd)
            raise
        os.close(write_fd)
        started = time.monotonic()
        process = cls(proc, started)

        def reader() -> None:
            try:
                copy_output(read_fd, output, output_limit, on_truncated)
            finally:
                process._output_done.set()

        threading.Thread(target=reader, daemon=True).start()
        return process

    async def wait(self) -> ExitInfo:
        returncode = await self._proc.wait()
        return exit_info(returncode, round(time.monotonic() - self._started, 3))

    def signal_group(self, sig: signal.Signals) -> None:
        with contextlib.suppress(ProcessLookupError, PermissionError):
            os.killpg(self.pid, sig)

    def alive(self) -> bool:
        """Whether any process of the group is left."""
        if self._proc.returncode is None:
            return True
        try:
            os.killpg(self.pid, 0)
        except ProcessLookupError, PermissionError:
            return False
        return True

    async def wait_output(self, timeout: float) -> None:
        """Wait, at most `timeout` seconds, for the output pipe to reach its end."""
        deadline = time.monotonic() + timeout
        while not self._output_done.is_set() and time.monotonic() < deadline:
            await asyncio.sleep(0.02)
