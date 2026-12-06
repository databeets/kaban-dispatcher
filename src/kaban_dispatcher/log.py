"""The dispatcher's log: one JSON object per line, never a token."""

import contextlib
import json
import os
import sys
import threading
from collections.abc import Collection, Hashable, Iterator
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, TextIO

from kaban_dispatcher.tokens import hide_tokens

DEFAULT_DEDUP_LIMIT = 10_000


class BoundedSet[T: Hashable](Collection[T]):
    """A set with a fixed maximum size that evicts the oldest entry (FIFO)."""

    def __init__(self, max_size: int = DEFAULT_DEDUP_LIMIT) -> None:
        if max_size < 1:
            raise ValueError("max_size must be at least 1")
        self._max_size = max_size
        self._items: dict[T, None] = {}

    @property
    def max_size(self) -> int:
        return self._max_size

    def add(self, item: T) -> None:
        if item in self._items:
            return
        if len(self._items) >= self._max_size:
            del self._items[next(iter(self._items))]
        self._items[item] = None

    def discard(self, item: T) -> None:
        self._items.pop(item, None)

    def clear(self) -> None:
        self._items.clear()

    def __contains__(self, item: object) -> bool:
        return item in self._items

    def __len__(self) -> int:
        return len(self._items)

    def __iter__(self) -> Iterator[T]:
        return iter(self._items)


# Every event of the log, with its level and the keys it adds to the common ones.
EVENTS: dict[str, tuple[str, tuple[str, ...]]] = {
    "dispatcher.started": ("info", ("version", "actor", "pid", "settings")),
    "dispatcher.stopping": ("info", ("reason", "signal")),
    "dispatcher.stopped": ("info", ("exit_status",)),
    "usage.error": ("error", ()),
    "config.invalid": ("error", ("key",)),
    "config.unknown_key": ("warn", ("key",)),
    "server.reachable": ("info", ()),
    "request.failed": ("warn", ("method", "path", "status", "retry_in")),
    "token.refused": ("error", ("method", "path")),
    "stream.connected": ("info", ()),
    "stream.lost": ("warn", ("reason",)),
    "sweep.started": ("info", ("trigger",)),
    "sweep.finished": ("info", ("claimed",)),
    "sweep.failed": ("warn", ()),
    "board.dropped": ("info", ()),
    "board.skipped": ("warn", ("reason",)),
    "card.skipped": ("info", ("lane", "lane_revision", "runner", "skill", "reason")),
    "run.claimed": (
        "info",
        ("lane", "lane_revision", "runner", "skill", "reporter", "adopted"),
    ),
    "claim.refused": ("info", ("lane", "lane_revision", "status", "reason")),
    "command.started": ("info", ("pid", "command", "workdir", "run_dir")),
    "command.start-failed": ("error", ()),
    "run.running": ("info", ()),
    "command.stopping": ("info", ("reason", "pid")),
    "command.killed": ("warn", ()),
    "output.truncated": ("info", ("limit",)),
    "command.ended": ("info", ("exit_status", "signal", "seconds")),
    "run.ended": ("info", ("state", "end_reason", "ended_by")),
    "run.reported": ("info", ("state", "reason")),
    "report.refused": ("info", ("status", "reason")),
    "run.unreported": ("error", ()),
    "card.moved": ("info", ("outcome", "from", "to")),
    "move.skipped": ("info", ("outcome", "reason")),
    "move.refused": ("warn", ("outcome", "to", "status", "reason")),
    "check.ok": ("info", ("subject",)),
    "check.problem": ("error", ("subject", "lane", "reason")),
    "check.note": ("info", ("subject", "profile", "reason")),
    "log.file-failed": ("error", ("path",)),
    "claim.given-up": ("warn", ("lane", "lane_revision")),
    "command.group-ended": ("info", ("pid",)),
    "command.record-failed": ("warn", ()),
    "command.record-dropped": ("warn", ("reason",)),
    "command.start-cancelled": ("warn", ()),
    "run.internal-error": ("error", ("error_type", "error")),
    "run.stalled": ("warn", ("idle_seconds", "elapsed_seconds", "last_step")),
    "run.recovered": ("info", ("elapsed_seconds", "last_step")),
}


def timestamp(moment: datetime | None = None) -> str:
    """UTC time as `YYYY-MM-DDTHH:MM:SS.mmmZ`."""
    moment = moment or datetime.now(UTC)
    return moment.strftime("%Y-%m-%dT%H:%M:%S.") + f"{moment.microsecond // 1000:03d}Z"


class Log:
    """Writes log lines to standard error and, when set, appends them to a file."""

    def __init__(
        self, stream: TextIO | None = None, *, once_limit: int = DEFAULT_DEDUP_LIMIT
    ) -> None:
        self._stream = stream if stream is not None else sys.stderr
        self._file_fd: int | None = None
        self._file_path: Path | None = None
        self._file_failed = False
        self._lock = threading.Lock()
        self._once: BoundedSet[Hashable] = BoundedSet(once_limit)

    def open_file(self, path: Path) -> None:
        """Append every later line to `path`, created with mode 0600 when missing."""
        self._file_path = path
        try:
            self._file_fd = os.open(path, os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o600)
        except OSError as error:
            self._file_failed = True
            self._write_stream(self._failure_line(error))

    def close(self) -> None:
        if self._file_fd is not None:
            os.close(self._file_fd)
            self._file_fd = None

    def once(self, key: Hashable) -> bool:
        """True the first time `key` is seen in this life of the program."""
        with self._lock:
            if key in self._once:
                return False
            self._once.add(key)
            return True

    def forget(self, key: Hashable) -> None:
        with self._lock:
            self._once.discard(key)

    def emit(
        self,
        event: str,
        message: str,
        *,
        board: str | None = None,
        card: str | None = None,
        run: str | None = None,
        level: str | None = None,
        **extra: Any,
    ) -> None:
        default_level, keys = EVENTS[event]
        line: dict[str, Any] = {
            "at": timestamp(),
            "level": level or default_level,
            "event": event,
            "board": board,
            "card": card,
            "run": run,
            "message": message,
        }
        for key in keys:
            line[key] = extra.pop(key, None)
        if extra:
            raise ValueError(f"unexpected keys for {event}: {sorted(extra)}")
        text = hide_tokens(json.dumps(line, ensure_ascii=True)) + "\n"
        with self._lock:
            self._write_stream(text)
            if self._file_fd is not None and not self._file_failed:
                try:
                    os.write(self._file_fd, text.encode("ascii"))
                except OSError as error:
                    self._file_failed = True
                    self._write_stream(self._failure_line(error))

    def _write_stream(self, text: str) -> None:
        with contextlib.suppress(OSError, ValueError):
            self._stream.write(text)
            self._stream.flush()

    def _failure_line(self, error: OSError) -> str:
        line = {
            "at": timestamp(),
            "level": "error",
            "event": "log.file-failed",
            "board": None,
            "card": None,
            "run": None,
            "message": f"cannot write the log file {self._file_path} "
            f"({error.strerror}); logging goes on on standard error only",
            "path": None if self._file_path is None else str(self._file_path),
        }
        return hide_tokens(json.dumps(line, ensure_ascii=True)) + "\n"
