"""Live run activity tracking: output/step counters and file mtime checks."""

from __future__ import annotations

import os
import re
import threading
import time
import unicodedata
from dataclasses import dataclass
from pathlib import Path

from kaban_dispatcher.tokens import hide_tokens

_MAX_STEP_SUMMARY = 80
_WHITESPACE = re.compile(r"\s+")
_SKIP_DIRS = frozenset({".git", "node_modules", ".venv", "__pycache__", ".mypy_cache"})
_MAX_SCAN_ENTRIES = 200


def sanitize_step_summary(text: str) -> str:
    """Single-line, token-free step summary of at most 80 characters."""
    safe = hide_tokens(text)
    cleaned = "".join(
        " " if unicodedata.category(ch) == "Cc" or ch in "\r\n\t\u2028\u2029" else ch
        for ch in safe
    )
    compact = _WHITESPACE.sub(" ", cleaned).strip()
    if len(compact) <= _MAX_STEP_SUMMARY:
        return compact
    return compact[: _MAX_STEP_SUMMARY - 3].rstrip() + "..."


@dataclass(frozen=True)
class ActivitySnapshot:
    """Point-in-time snapshot of a running command's observed activity."""

    elapsed_s: float
    idle_s: float
    bytes_received: int
    step_count: int
    last_step_summary: str | None


class ActivityTracker:
    """Thread-safe tracker of command stdout/stderr bytes and structured steps."""

    def __init__(self, started_mono: float | None = None) -> None:
        now = time.monotonic() if started_mono is None else started_mono
        self._lock = threading.Lock()
        self._started_mono = now
        self._last_activity_mono = now
        self._bytes_received = 0
        self._step_count = 0
        self._last_step_summary: str | None = None

    @property
    def started_mono(self) -> float:
        with self._lock:
            return self._started_mono

    @property
    def last_activity_mono(self) -> float:
        with self._lock:
            return self._last_activity_mono

    @property
    def bytes_received(self) -> int:
        with self._lock:
            return self._bytes_received

    @property
    def step_count(self) -> int:
        with self._lock:
            return self._step_count

    @property
    def last_step_summary(self) -> str | None:
        with self._lock:
            return self._last_step_summary

    def record_bytes(self, n: int, now_mono: float | None = None) -> None:
        """Record `n` received bytes from stdout or stderr."""
        if n <= 0:
            return
        now = time.monotonic() if now_mono is None else now_mono
        with self._lock:
            self._bytes_received += n
            if now > self._last_activity_mono:
                self._last_activity_mono = now

    def record_step(
        self,
        index: int | None,
        summary: str | None = None,
        now_mono: float | None = None,
    ) -> None:
        """Record a structured step event with optional index and summary."""
        now = time.monotonic() if now_mono is None else now_mono
        sanitized = sanitize_step_summary(summary) if summary is not None else ""
        with self._lock:
            if now > self._last_activity_mono:
                self._last_activity_mono = now
            if index is not None and index >= 0:
                self._step_count = max(self._step_count, index if index > 0 else 1)
            else:
                self._step_count += 1
            if sanitized:
                self._last_step_summary = sanitized

    def snapshot(self, now_mono: float | None = None) -> ActivitySnapshot:
        """Return a consistent snapshot of elapsed/idle times and counters."""
        now = time.monotonic() if now_mono is None else now_mono
        with self._lock:
            elapsed = max(0.0, now - self._started_mono)
            idle = max(0.0, now - self._last_activity_mono)
            return ActivitySnapshot(
                elapsed_s=elapsed,
                idle_s=idle,
                bytes_received=self._bytes_received,
                step_count=self._step_count,
                last_step_summary=self._last_step_summary,
            )


def _stat_mtime(path: Path) -> float | None:
    try:
        return os.stat(path).st_mtime
    except OSError:
        return None


def latest_activity_mtime(
    output_log: Path | None,
    worktree_path: Path | None,
    *,
    after_wall: float | None = None,
) -> float | None:
    """Latest file modification timestamp (epoch seconds) across output.log & worktree.

    Only timestamps strictly newer than `after_wall` (when provided) count as new
    post-start activity, so initial directory/file creation never resets idle time.
    """
    latest: float | None = None

    def consider(mtime: float | None) -> None:
        nonlocal latest
        if mtime is None:
            return
        if after_wall is not None and mtime <= after_wall:
            return
        if latest is None or mtime > latest:
            latest = mtime

    if output_log is not None:
        try:
            st = os.stat(output_log)
        except OSError:
            st = None
        if st is not None and st.st_size > 0:
            consider(st.st_mtime)

    if worktree_path is not None:
        consider(_stat_mtime(worktree_path))
        # Check worktree git metadata for commits / staging activity.
        git_entry = worktree_path / ".git"
        if git_entry.is_file():
            try:
                text = git_entry.read_text(encoding="utf-8", errors="replace").strip()
            except OSError:
                text = ""
            if text.startswith("gitdir:"):
                gitdir = Path(text.removeprefix("gitdir:").strip())
                if not gitdir.is_absolute():
                    gitdir = (worktree_path / gitdir).resolve()
                consider(_stat_mtime(gitdir / "index"))
                consider(_stat_mtime(gitdir / "HEAD"))
                consider(_stat_mtime(gitdir / "logs" / "HEAD"))
        elif git_entry.is_dir():
            consider(_stat_mtime(git_entry / "index"))
            consider(_stat_mtime(git_entry / "HEAD"))
            consider(_stat_mtime(git_entry / "logs" / "HEAD"))

        # Bounded shallow scan (depth <= 2) so huge trees cannot stall the monitor.
        scanned = 0
        try:
            with os.scandir(worktree_path) as level1:
                for entry in level1:
                    if scanned >= _MAX_SCAN_ENTRIES:
                        break
                    scanned += 1
                    if entry.name in _SKIP_DIRS:
                        continue
                    try:
                        st = entry.stat(follow_symlinks=False)
                    except OSError:
                        continue
                    consider(st.st_mtime)
                    if entry.is_dir(follow_symlinks=False):
                        try:
                            with os.scandir(entry.path) as level2:
                                for sub in level2:
                                    if scanned >= _MAX_SCAN_ENTRIES:
                                        break
                                    scanned += 1
                                    if sub.name in _SKIP_DIRS:
                                        continue
                                    try:
                                        sub_st = sub.stat(follow_symlinks=False)
                                    except OSError:
                                        continue
                                    consider(sub_st.st_mtime)
                        except OSError:
                            continue
        except OSError:
            pass

    return latest
