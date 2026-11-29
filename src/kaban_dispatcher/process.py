"""A started command: its own process group, its output file and its exit."""

import asyncio
import calendar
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
from dataclasses import dataclass
from pathlib import Path
from typing import TypeGuard

from kaban_dispatcher.adapters.base import ExitInfo, InvalidRecord

_CHUNK = 64 * 1024
_MAX_STDOUT_LINE = 2 * 1024 * 1024


def start_time(pid: int) -> float | None:
    """The process's start, in seconds since the Unix epoch, or None if not running.

    To the microsecond where the system gives it (macOS through `sysctl`, Linux
    through `/proc`), so that a process id reused within the same second does not
    match; `ps -o lstart=` (to the second) elsewhere.
    """
    if sys.platform == "darwin":
        return _darwin_start_time(pid)
    if sys.platform.startswith("linux"):
        return _linux_start_time(pid)
    return _ps_start_time(pid)


# sysctl names: CTL_KERN, KERN_PROC, KERN_PROC_PID and KERN_PROC_PGRP.
_KERN_PROC_PID = (1, 14, 1)
_KERN_PROC_PGRP = (1, 14, 2)
# The size of `struct kinfo_proc` on 64-bit macOS; its first field is
# `struct extern_proc`, whose first field is the start time as a `struct timeval`.
_KINFO_PROC_SIZE = 648


def _timeval_seconds(raw: bytes, offset: int) -> float | None:
    seconds, micros = struct.unpack_from("=qi", raw, offset)
    return None if seconds == 0 else round(seconds + micros / 1_000_000, 6)


def _darwin_start_time(pid: int) -> float | None:
    libc = ctypes.CDLL(None, use_errno=True)
    names = (ctypes.c_int * 4)(*_KERN_PROC_PID, pid)
    buffer = ctypes.create_string_buffer(_KINFO_PROC_SIZE)
    size = ctypes.c_size_t(_KINFO_PROC_SIZE)
    if libc.sysctl(names, 4, buffer, ctypes.byref(size), None, 0) != 0:
        return None
    if size.value < 16:
        return None  # no such process
    return _timeval_seconds(buffer.raw, 0)


def group_start_times(pgid: int) -> list[float]:
    """The start times of the members of a process group, as `start_time` gives."""
    if sys.platform == "darwin":
        return _darwin_group_start_times(pgid)
    if sys.platform.startswith("linux"):
        return _linux_group_start_times(pgid)
    return []


def _darwin_group_start_times(pgid: int) -> list[float]:
    libc = ctypes.CDLL(None, use_errno=True)
    names = (ctypes.c_int * 4)(*_KERN_PROC_PGRP, pgid)
    size = ctypes.c_size_t(0)
    if libc.sysctl(names, 4, None, ctypes.byref(size), None, 0) != 0:
        return []
    room = size.value + 8 * _KINFO_PROC_SIZE  # the group may grow meanwhile
    buffer = ctypes.create_string_buffer(room)
    size = ctypes.c_size_t(room)
    if libc.sysctl(names, 4, buffer, ctypes.byref(size), None, 0) != 0:
        return []
    times = []
    for offset in range(0, size.value - _KINFO_PROC_SIZE + 1, _KINFO_PROC_SIZE):
        seconds = _timeval_seconds(buffer.raw, offset)
        if seconds is not None:
            times.append(seconds)
    return times


def _linux_boot_time() -> float | None:
    try:
        for line in Path("/proc/stat").read_text().splitlines():
            if line.startswith("btime "):
                return float(line.split()[1])
    except OSError, ValueError:
        return None
    return None


def _linux_stat(text: str) -> list[str]:
    return text[text.rfind(")") + 2 :].split()


def _linux_seconds(ticks: str) -> float | None:
    boot = _linux_boot_time()
    if boot is None:
        return None
    return round(boot + int(ticks) / os.sysconf("SC_CLK_TCK"), 6)


def _linux_start_time(pid: int) -> float | None:
    try:
        fields = _linux_stat(Path(f"/proc/{pid}/stat").read_text())
    except OSError:
        return None
    return _linux_seconds(fields[19]) if len(fields) > 19 else None


def _linux_group_start_times(pgid: int) -> list[float]:
    times = []
    for entry in Path("/proc").iterdir():
        if not entry.name.isdigit():
            continue
        try:
            fields = _linux_stat((entry / "stat").read_text())
        except OSError:
            continue
        if len(fields) > 19 and fields[2] == str(pgid):
            seconds = _linux_seconds(fields[19])
            if seconds is not None:
                times.append(seconds)
    return times


def _ps_start_time(pid: int) -> float | None:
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
    if done.returncode != 0 or not text:
        return None
    try:
        return float(calendar.timegm(time.strptime(text, "%a %b %d %H:%M:%S %Y")))
    except ValueError:
        return None


def own_groups() -> set[int]:
    """Process groups a record may never name: the dispatcher's own and its parent's."""
    groups = {os.getpgrp(), os.getpid()}
    with contextlib.suppress(OSError):
        groups.add(os.getpgid(os.getppid()))
    return groups


@dataclass(frozen=True)
class Record:
    """A process record: the command's group, its start, and how long it may run."""

    pgid: int
    start_time: float
    max_seconds: float
    board: str
    card: str
    run: str


def write_record(path: Path, record: Record) -> None:
    """Write a process record (mode 0600); its folder is made (0700) when missing."""
    with contextlib.suppress(FileExistsError):
        os.mkdir(path.parent, 0o700)
    data = json.dumps(
        {
            "board": record.board,
            "card": record.card,
            "run": record.run,
            "pgid": record.pgid,
            "start_time": record.start_time,
            "max_seconds": record.max_seconds,
        }
    ).encode()
    flags = os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_NOFOLLOW
    fd = os.open(path, flags, 0o600)
    try:
        os.fchmod(fd, 0o600)
        os.write(fd, data)
    finally:
        os.close(fd)


def read_record(path: Path) -> Record | None:
    """The record at `path`, read without following a link; None when there is none.

    Raise `InvalidRecord` for one whose fields are wrong, or whose `pgid` is not
    above 1 or names the dispatcher's own group, its own id or its parent's group.
    """
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except OSError:
        return None
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise InvalidRecord("not a regular file")
        data = json.loads(os.read(fd, 4096))
    except (OSError, ValueError) as error:
        raise InvalidRecord(str(error)) from None
    finally:
        os.close(fd)
    if not isinstance(data, dict):
        raise InvalidRecord("not an object")
    pgid, started, limit = (
        data.get("pgid"),
        data.get("start_time"),
        data.get("max_seconds"),
    )
    names = [data.get(key) for key in ("board", "card", "run")]
    if type(pgid) is not int or pgid <= 1 or pgid in own_groups():
        raise InvalidRecord("its pgid cannot be the command's")
    if not (_number(started) and _number(limit)):
        raise InvalidRecord("no start_time or max_seconds")
    if not all(isinstance(name, str) and name for name in names):
        raise InvalidRecord("no board, card or run")
    board, card, run = (str(name) for name in names)
    return Record(pgid, float(started), float(limit), board, card, run)


def _number(value: object) -> TypeGuard[float]:
    return type(value) in (int, float)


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
    on_activity: Callable[[int], None] | None = None,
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
            if on_activity is not None:
                with contextlib.suppress(Exception):
                    on_activity(len(chunk))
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


class _OutputSink:
    """Thread-safe bounded writer to `output.log`, shared across pipes."""

    def __init__(
        self, output: Path, limit: int, on_truncated: Callable[[], None]
    ) -> None:
        self._output = output
        self._limit = limit
        self._on_truncated = on_truncated
        self._lock = threading.Lock()
        self._kept = 0
        self._truncated = False
        self._last = b"\n"

    def write(self, chunk: bytes) -> None:
        with self._lock:
            if self._truncated or not chunk:
                return
            room = self._limit - self._kept
            part = chunk[:room]
            with self._output.open("ab") as file:
                if part:
                    file.write(part)
                    file.flush()
                    self._kept += len(part)
                    self._last = part[-1:]
                if len(chunk) > room:
                    self._truncated = True
                    prefix = b"" if self._last == b"\n" else b"\n"
                    file.write(prefix + truncation_line(self._limit))
                    file.flush()
                    self._on_truncated()


def _copy_to_sink(
    read_fd: int,
    sink: _OutputSink,
    on_activity: Callable[[int], None] | None = None,
) -> None:
    try:
        while True:
            try:
                chunk = os.read(read_fd, _CHUNK)
            except OSError:
                break
            if not chunk:
                break
            if on_activity is not None:
                with contextlib.suppress(Exception):
                    on_activity(len(chunk))
            sink.write(chunk)
    finally:
        os.close(read_fd)


def _emit_stdout_lines(
    chunk: bytes,
    buf: bytearray,
    discard: bool,
    on_line: Callable[[bytes], None],
    max_line: int = _MAX_STDOUT_LINE,
) -> bool:
    """Split `chunk` on newlines into `on_line`, bounding buffered line length."""
    pos = 0
    n = len(chunk)
    while pos < n:
        nl = chunk.find(b"\n", pos)
        if nl == -1:
            part = chunk[pos:]
            if not discard:
                if len(buf) + len(part) > max_line:
                    buf.clear()
                    discard = True
                else:
                    buf.extend(part)
            break
        part = chunk[pos:nl]
        pos = nl + 1
        if discard:
            discard = False
            continue
        if len(buf) + len(part) > max_line:
            buf.clear()
            continue
        buf.extend(part)
        line = bytes(buf)
        buf.clear()
        with contextlib.suppress(Exception):
            on_line(line)
    return discard


def _copy_stdout_and_sink(
    read_fd: int,
    stdout_file: Path | None,
    stdout_limit: int,
    sink: _OutputSink,
    on_stdout_line: Callable[[bytes], None] | None = None,
    max_line: int = _MAX_STDOUT_LINE,
    on_activity: Callable[[int], None] | None = None,
) -> None:
    kept = 0
    buf = bytearray()
    discard = False
    fd: int | None = None
    if stdout_file is not None:
        fd = os.open(
            stdout_file, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_NOFOLLOW, 0o600
        )
    try:
        if fd is not None:
            os.fchmod(fd, 0o600)
        while True:
            try:
                chunk = os.read(read_fd, _CHUNK)
            except OSError:
                break
            if not chunk:
                break
            if on_activity is not None:
                with contextlib.suppress(Exception):
                    on_activity(len(chunk))
            if fd is not None and kept < stdout_limit:
                part = chunk[: stdout_limit - kept]
                if part:
                    view = memoryview(part)
                    while view:
                        written = os.write(fd, view)
                        view = view[written:]
                    kept += len(part)
            sink.write(chunk)
            if on_stdout_line is not None:
                discard = _emit_stdout_lines(
                    chunk, buf, discard, on_stdout_line, max_line
                )
        if on_stdout_line is not None and buf and not discard:
            with contextlib.suppress(Exception):
                on_stdout_line(bytes(buf))
    finally:
        if fd is not None:
            os.close(fd)
        os.close(read_fd)


class Process:
    """A command started as the leader of a new process group."""

    def __init__(
        self,
        proc: asyncio.subprocess.Process,
        started: float,
        output_done: tuple[threading.Event, ...] | None = None,
    ) -> None:
        self._proc = proc
        self._started = started
        self.pid: int = proc.pid
        self._output_done: tuple[threading.Event, ...] = (
            output_done if output_done is not None else (threading.Event(),)
        )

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
        on_cancelled: Callable[[int], None] = lambda pid: None,
        *,
        stdout_file: Path | None = None,
        stdout_limit: int | None = None,
        on_stdout_line: Callable[[bytes], None] | None = None,
        on_activity: Callable[[int], None] | None = None,
    ) -> Process:
        """Start the command; raise `OSError` when it cannot start.

        `on_started(pid)` runs at once once the process exists (to record it).
        From the process's start until it is returned, nothing can interrupt this
        without the process being ended: the spawn is shielded from cancellation,
        and what follows it does not wait for anything.
        """
        split_stdout = stdout_file is not None or on_stdout_line is not None
        if not split_stdout:
            read_fd, write_fd = os.pipe()
            out_read: int | None = None
            out_write: int | None = None
            stdout_fd = write_fd
            stderr_fd = write_fd
        else:
            out_read, out_write = os.pipe()
            read_fd, write_fd = os.pipe()
            stdout_fd = out_write
            stderr_fd = write_fd

        spawn = asyncio.ensure_future(
            asyncio.create_subprocess_exec(
                *argv,
                cwd=cwd,
                env=dict(env),
                stdin=asyncio.subprocess.DEVNULL,
                stdout=stdout_fd,
                stderr=stderr_fd,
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
        if out_write is not None:
            os.close(out_write)
        try:
            proc = spawn.result()
        except BaseException:
            os.close(read_fd)
            if out_read is not None:
                os.close(out_read)
            if cancelled:
                raise asyncio.CancelledError() from None
            raise
        try:
            if cancelled:
                raise asyncio.CancelledError()
            if not split_stdout:
                single_done = threading.Event()
                process = cls(proc, time.monotonic(), (single_done,))
                on_started(proc.pid)

                def reader() -> None:
                    try:
                        copy_output(
                            read_fd, output, output_limit, on_truncated, on_activity
                        )
                    finally:
                        single_done.set()

                threading.Thread(target=reader, daemon=True).start()
            else:
                assert out_read is not None
                out_done = threading.Event()
                err_done = threading.Event()
                process = cls(proc, time.monotonic(), (out_done, err_done))
                on_started(proc.pid)
                sink = _OutputSink(output, output_limit, on_truncated)
                cap = output_limit if stdout_limit is None else stdout_limit

                def out_reader() -> None:
                    try:
                        _copy_stdout_and_sink(
                            out_read,
                            stdout_file,
                            cap,
                            sink,
                            on_stdout_line,
                            on_activity=on_activity,
                        )
                    finally:
                        out_done.set()

                def err_reader() -> None:
                    try:
                        _copy_to_sink(read_fd, sink, on_activity=on_activity)
                    finally:
                        err_done.set()

                threading.Thread(target=out_reader, daemon=True).start()
                threading.Thread(target=err_reader, daemon=True).start()
            return process
        except BaseException:
            with contextlib.suppress(ProcessLookupError, PermissionError):
                os.killpg(proc.pid, signal.SIGKILL)
            os.close(read_fd)
            if out_read is not None:
                os.close(out_read)
            if cancelled:
                on_cancelled(proc.pid)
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
        while (
            not all(ev.is_set() for ev in self._output_done)
            and time.monotonic() < deadline
        ):
            await asyncio.sleep(0.02)
