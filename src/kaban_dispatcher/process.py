"""A started command: its own process group, its output file and its exit."""

import asyncio
import contextlib
import ctypes
import json
import os
import signal
import stat
import struct
import subprocess
import sys
import threading
import time
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path

from kaban_dispatcher.adapters.base import ExitInfo

_CHUNK = 64 * 1024


def start_time(pid: int) -> str | None:
    """The process's start time as the system reports it, or None if not running.

    To the microsecond where the system gives it (macOS through `sysctl`, Linux
    through `/proc`), so that a process id reused within the same second does not
    match; `ps -o lstart=` (to the second) elsewhere. Compared only for equality.
    """
    if sys.platform == "darwin":
        return _darwin_start_time(pid)
    if sys.platform.startswith("linux"):
        return _linux_start_time(pid)
    return _ps_start_time(pid)


# sysctl names: CTL_KERN, KERN_PROC, KERN_PROC_PID.
_KERN_PROC_PID = (1, 14, 1)
# The size of `struct kinfo_proc` on 64-bit macOS; its first field is
# `struct extern_proc`, whose first field is the start time as a `struct timeval`.
_KINFO_PROC_SIZE = 648


def _darwin_start_time(pid: int) -> str | None:
    libc = ctypes.CDLL(None, use_errno=True)
    names = (ctypes.c_int * 4)(*_KERN_PROC_PID, pid)
    buffer = ctypes.create_string_buffer(_KINFO_PROC_SIZE)
    size = ctypes.c_size_t(_KINFO_PROC_SIZE)
    if libc.sysctl(names, 4, buffer, ctypes.byref(size), None, 0) != 0:
        return None
    if size.value < 16:
        return None  # no such process
    seconds, micros = struct.unpack_from("=qi", buffer.raw, 0)
    if seconds == 0:
        return None
    return f"{seconds}.{micros:06d}"


def _linux_start_time(pid: int) -> str | None:
    try:
        text = Path(f"/proc/{pid}/stat").read_text()
    except OSError:
        return None
    fields = text[text.rfind(")") + 2 :].split()
    return f"ticks:{fields[19]}" if len(fields) > 19 else None


def _ps_start_time(pid: int) -> str | None:
    env = {"PATH": os.environ.get("PATH", os.defpath), "LC_ALL": "C", "TZ": "UTC"}
    try:
        done = subprocess.run(
            ["ps", "-o", "lstart=", "-p", str(pid)],
            env=env,
            capture_output=True,
            text=True,
            timeout=5,
            stdin=subprocess.DEVNULL,
        )
    except OSError, subprocess.SubprocessError:
        return None
    text = " ".join(done.stdout.split())
    return text if done.returncode == 0 and text else None


def write_record(path: Path, pgid: int, started: str) -> None:
    """Record the command's process group and start time (mode 0600).

    The folder of the records is made (mode 0700) when it is missing.
    """
    with contextlib.suppress(FileExistsError):
        os.mkdir(path.parent, 0o700)
    data = json.dumps({"pgid": pgid, "start_time": started}).encode()
    flags = os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_NOFOLLOW
    fd = os.open(path, flags, 0o600)
    try:
        os.fchmod(fd, 0o600)
        os.write(fd, data)
    finally:
        os.close(fd)


def read_record(path: Path) -> tuple[int, str] | None:
    """The recorded process group and start time, read without following a link."""
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except OSError:
        return None
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            return None
        data = json.loads(os.read(fd, 4096))
        pgid, started = data["pgid"], data["start_time"]
    except OSError, ValueError, KeyError, TypeError:
        return None
    finally:
        os.close(fd)
    if type(pgid) is not int or pgid <= 1 or not isinstance(started, str):
        return None
    if not started:
        return None
    return pgid, started


def group_alive(pgid: int) -> bool:
    try:
        os.killpg(pgid, 0)
    except ProcessLookupError, PermissionError:
        return False
    return True


async def end_group(pgid: int, grace: float) -> bool:
    """SIGTERM to the group, then SIGKILL after `grace`; True when it was killed."""
    with contextlib.suppress(ProcessLookupError, PermissionError):
        os.killpg(pgid, signal.SIGTERM)
    deadline = time.monotonic() + grace
    while group_alive(pgid) and time.monotonic() < deadline:
        await asyncio.sleep(0.05)
    if not group_alive(pgid):
        return False
    with contextlib.suppress(ProcessLookupError, PermissionError):
        os.killpg(pgid, signal.SIGKILL)
    return True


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
        on_started: Callable[[int], None] = lambda pid: None,
    ) -> Process:
        """Start the command; raise `OSError` when it cannot start.

        `on_started(pid)` runs at once once the process exists (to record it).
        From the process's start until it is returned, nothing can interrupt this
        without the process being ended: the spawn is shielded from cancellation,
        and what follows it does not wait for anything.
        """
        read_fd, write_fd = os.pipe()
        spawn = asyncio.ensure_future(
            asyncio.create_subprocess_exec(
                *argv,
                cwd=cwd,
                env=dict(env),
                stdin=asyncio.subprocess.DEVNULL,
                stdout=write_fd,
                stderr=write_fd,
                start_new_session=True,
            )
        )
        cancelled = False
        while not spawn.done():
            try:
                await asyncio.wait({spawn})
            except asyncio.CancelledError:
                cancelled = True  # let the spawn finish, then end what it started
        os.close(write_fd)
        try:
            proc = spawn.result()
        except BaseException:
            os.close(read_fd)
            if cancelled:
                raise asyncio.CancelledError() from None
            raise
        try:
            if cancelled:
                raise asyncio.CancelledError()
            process = cls(proc, time.monotonic())
            on_started(proc.pid)

            def reader() -> None:
                try:
                    copy_output(read_fd, output, output_limit, on_truncated)
                finally:
                    process._output_done.set()

            threading.Thread(target=reader, daemon=True).start()
            return process
        except BaseException:
            with contextlib.suppress(ProcessLookupError, PermissionError):
                os.killpg(proc.pid, signal.SIGKILL)
            os.close(read_fd)
            raise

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
