"""Rolling historical ETA persistence, running-card & queue-aware ETA estimation."""

from __future__ import annotations

import contextlib
import heapq
import json
import math
import os
import re
import statistics
import tempfile
import threading
import unicodedata
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path

from kaban_dispatcher.config import Profile
from kaban_dispatcher.model import Card, Workflow
from kaban_dispatcher.rules import resolve_card_target
from kaban_dispatcher.tokens import hide_tokens

MAX_HISTORY_SAMPLES = 20
MIN_EXPECTED_SECONDS = 30.0
MAX_EXPECTED_SECONDS = 14_400.0
_MAX_ETA_NOTE_CHARS = 200
_WHITESPACE = re.compile(r"\s+")

_LANE_DEFAULT_SECONDS: dict[str, float] = {
    **{lane: 300.0 for lane in ("land",)},
    **{lane: 360.0 for lane in ("propose", "plan", "review", "triage")},
    **{lane: 900.0 for lane in ("implement", "build", "fix", "verify")},
}
_FALLBACK_DEFAULT_SECONDS = 600.0


def format_utc(moment: datetime) -> str:
    """Format a datetime as UTC `YYYY-MM-DDTHH:MM:SSZ`."""
    return moment.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def parse_utc(text: str) -> datetime | None:
    """Parse UTC `YYYY-MM-DDTHH:MM:SSZ` into an aware datetime, or None if invalid."""
    try:
        return datetime.strptime(text, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=UTC)
    except ValueError:
        return None


def fmt_dur(seconds: float) -> str:
    """Compact human duration such as `45s`, `3m 20s`, `15m`, or `1h 30m`."""
    total = max(0, int(round(seconds)))
    if total < 60:
        return f"{total}s"
    if total < 3600:
        mins, rem = divmod(total, 60)
        if mins < 10 and rem > 0:
            return f"{mins}m {rem}s"
        return f"{round(total / 60)}m"
    total_mins = round(total / 60)
    hours, rem_mins = divmod(total_mins, 60)
    return f"{hours}h {rem_mins}m" if rem_mins else f"{hours}h"


def sanitize_eta_note(text: str) -> str:
    """Single-line, token-free note of at most 200 characters."""
    safe = hide_tokens(text)
    cleaned = "".join(
        " " if unicodedata.category(ch) == "Cc" or ch in "\r\n\t\u2028\u2029" else ch
        for ch in safe
    )
    compact = _WHITESPACE.sub(" ", cleaned).strip()
    if len(compact) <= _MAX_ETA_NOTE_CHARS:
        return compact
    return compact[: _MAX_ETA_NOTE_CHARS - 3].rstrip() + "..."


@dataclass(frozen=True)
class EtaEstimate:
    """Computed ETA payload and remaining duration for a card."""

    eta: str | None
    eta_status: str | None
    eta_note: str | None
    remaining_seconds: float


class EtaHistory:
    """Rolling duration history per `lane:profile`, persisted atomically (mode 0600)."""

    def __init__(self, path: Path) -> None:
        self._path = path
        self._lock = threading.Lock()
        self._samples: dict[str, list[float]] = {}
        self._load()

    def _load(self) -> None:
        try:
            raw = self._path.read_bytes()
        except OSError:
            return
        try:
            data = json.loads(raw.decode("utf-8"))
        except ValueError:
            return
        if not isinstance(data, dict):
            return
        loaded: dict[str, list[float]] = {}
        for key, values in data.items():
            if not isinstance(key, str) or not isinstance(values, list):
                continue
            valid = [
                float(v)
                for v in values
                if type(v) in (int, float) and math.isfinite(v) and v > 0
            ]
            if valid:
                loaded[key] = valid[-MAX_HISTORY_SAMPLES:]
        self._samples = loaded

    def _save_locked(self) -> None:
        payload = (json.dumps(self._samples, sort_keys=True, indent=2) + "\n").encode(
            "utf-8"
        )
        parent = self._path.parent
        tmp_path: Path | None = None
        try:
            os.makedirs(parent, mode=0o700, exist_ok=True)
            fd, tmp_name = tempfile.mkstemp(
                dir=parent, prefix=".eta-history-", suffix=".tmp"
            )
            tmp_path = Path(tmp_name)
            try:
                os.fchmod(fd, 0o600)
                view = memoryview(payload)
                while view:
                    written = os.write(fd, view)
                    view = view[written:]
            finally:
                os.close(fd)
            os.replace(tmp_path, self._path)
            tmp_path = None
        except OSError:
            if tmp_path is not None:
                with contextlib.suppress(OSError):
                    tmp_path.unlink()

    def record(self, lane: str, profile_name: str, seconds: float) -> None:
        """Record a completed (`done` or `needs-input`) run duration in seconds."""
        if not math.isfinite(seconds) or seconds <= 0:
            return
        key = f"{lane}:{profile_name}"
        with self._lock:
            bucket = self._samples.setdefault(key, [])
            bucket.append(round(float(seconds), 3))
            if len(bucket) > MAX_HISTORY_SAMPLES:
                del bucket[:-MAX_HISTORY_SAMPLES]
            self._save_locked()

    def samples(self, lane: str, profile_name: str) -> tuple[float, ...]:
        """Recorded samples for `lane:profile_name`."""
        key = f"{lane}:{profile_name}"
        with self._lock:
            return tuple(self._samples.get(key, ()))

    def expected_seconds(
        self,
        lane: str,
        profile_name: str,
        default_override: float | None = None,
    ) -> float:
        """Median recorded duration (clamped [30, 14400]), override, or default."""
        key = f"{lane}:{profile_name}"
        with self._lock:
            bucket = self._samples.get(key)
            if bucket:
                med = float(statistics.median(bucket))
                return max(MIN_EXPECTED_SECONDS, min(MAX_EXPECTED_SECONDS, med))
        if default_override is not None:
            return float(default_override)
        return _LANE_DEFAULT_SECONDS.get(lane, _FALLBACK_DEFAULT_SECONDS)


def estimate_running(
    now_utc: datetime,
    elapsed_s: float,
    idle_s: float,
    expected_s: float,
    stall_threshold_s: float,
    step_summary: str | None = None,
) -> EtaEstimate:
    """Compute ETA status, timestamp and note for a currently running card."""
    elapsed = max(0.0, float(elapsed_s))
    idle = max(0.0, float(idle_s))
    expected = max(1.0, float(expected_s))
    step = sanitize_eta_note(step_summary) if step_summary else ""

    if idle >= stall_threshold_s and elapsed >= stall_threshold_s:
        remaining = max(120.0, expected * 0.25)
        eta_status = "stuck"
        raw_note = f"No activity for {fmt_dur(idle)}" + (
            f" · last: {step}" if step else ""
        )
    elif elapsed < expected * 0.85:
        remaining = max(30.0, expected - elapsed)
        eta_status = "on-track"
        raw_note = (
            f"{step} ({fmt_dur(elapsed)} elapsed)"
            if step
            else f"Active · {fmt_dur(elapsed)} elapsed"
        )
    else:
        over = max(0.0, elapsed - expected * 0.85)
        remaining = max(90.0, (expected * 0.3) / (1.0 + over / max(expected, 60.0)))
        eta_status = "delayed" if elapsed > expected else "on-track"
        raw_note = (
            f"{step} ({fmt_dur(elapsed)} elapsed)"
            if step
            else f"Running longer than typical ({fmt_dur(elapsed)} elapsed)"
        )

    eta = format_utc(now_utc + timedelta(seconds=remaining))
    return EtaEstimate(
        eta=eta,
        eta_status=eta_status,
        eta_note=sanitize_eta_note(raw_note),
        remaining_seconds=remaining,
    )


def _init_slot_heap(capacity: int, busy_remaining: Sequence[float]) -> list[float]:
    cap = max(1, capacity)
    cleaned = [max(0.0, float(rem)) for rem in busy_remaining]
    if len(cleaned) < cap:
        heap = [0.0] * (cap - len(cleaned)) + cleaned
    else:
        heap = sorted(cleaned)[-cap:]
    heapq.heapify(heap)
    return heap


def _allocate_paired_slot(
    global_slots: list[float], profile_slots: list[float], expected: float
) -> tuple[float, float]:
    """Allocate the earliest slot respecting both global and per-profile pools.

    When one pool frees later than the other, reuses the latest slot in the
    earlier pool that is already free by `start_wait`, preserving idle slots
    for other profiles.
    """
    g_earliest = global_slots[0]
    p_earliest = profile_slots[0]
    start_wait = max(g_earliest, p_earliest)
    finish_in = start_wait + expected

    _replace_best_slot(global_slots, start_wait, finish_in)
    _replace_best_slot(profile_slots, start_wait, finish_in)
    return start_wait, finish_in


def _replace_best_slot(heap: list[float], start_wait: float, finish_in: float) -> None:
    """Replace largest slot <= start_wait (or minimum slot) with finish_in."""
    best_idx = 0
    best_val = heap[0]
    for idx, val in enumerate(heap):
        if val <= start_wait and val > best_val:
            best_idx = idx
            best_val = val
    heap[best_idx] = finish_in
    heapq.heapify(heap)


def estimate_board_cards(
    now_utc: datetime,
    workflow: Workflow,
    cards: Sequence[Card],
    running_estimates: Mapping[str, tuple[str, float]],
    max_runs: int,
    profiles: Mapping[str, Profile],
    history: EtaHistory,
    *,
    other_running: Sequence[tuple[str, float]] = (),
    default_runner: str | None = None,
) -> dict[str, EtaEstimate]:
    """Simulate slot allocation for queued and blocked cards in served agent lanes.

    Non-agent lanes, cards with existing runs, and unserved profiles are skipped so
    human-gated/done lanes and manual ETAs are never overwritten.
    """
    all_active: list[tuple[str, float]] = [
        *running_estimates.values(),
        *other_running,
    ]
    global_slots = _init_slot_heap(max_runs, [rem for _, rem in all_active])
    profile_slots: dict[str, list[float]] = {}
    for pname, prof in profiles.items():
        busy = [rem for active_prof, rem in all_active if active_prof == pname]
        profile_slots[pname] = _init_slot_heap(prof.max_parallel, busy)

    cards_by_id = {card.id: card for card in cards}
    ordered = sorted(cards, key=lambda card: (card.number, card.id))

    ready_cards: list[tuple[Card, str, Profile]] = []
    blocked_cards: list[tuple[Card, str, Profile, list[str]]] = []

    for card in ordered:
        if card.id in running_estimates or card.run is not None:
            continue
        lane = workflow.lanes.get(card.lane)
        if lane is None:
            continue
        target = resolve_card_target(
            lane,
            card.type,
            profiles,
            default_runner=default_runner,
            card=card,
        )
        if target is None:
            continue
        _skill_name, runner = target
        profile = profiles[runner]
        blockers = [
            dep
            for dep in card.depends_on
            if (other := cards_by_id.get(dep)) is None
            or workflow.lane_kind(other.lane) != "done"
        ]
        if blockers:
            blocked_cards.append((card, lane.slug, profile, blockers))
        else:
            ready_cards.append((card, lane.slug, profile))

    estimates: dict[str, EtaEstimate] = {}
    known_remaining: dict[str, float] = {
        cid: max(0.0, float(rem)) for cid, (_, rem) in running_estimates.items()
    }

    for pos, (card, lane_slug, profile) in enumerate(ready_cards, start=1):
        expected = history.expected_seconds(
            lane_slug, profile.name, profile.default_eta_seconds
        )
        start_wait, finish_in = _allocate_paired_slot(
            global_slots, profile_slots[profile.name], expected
        )
        if start_wait >= 30.0:
            note = f"Queued #{pos} · starts in ~{fmt_dur(start_wait)}"
        else:
            note = f"Queued #{pos} · est. {fmt_dur(expected)}"
        est = EtaEstimate(
            eta=format_utc(now_utc + timedelta(seconds=finish_in)),
            eta_status="queued",
            eta_note=sanitize_eta_note(note),
            remaining_seconds=finish_in,
        )
        estimates[card.id] = est
        known_remaining[card.id] = finish_in

    # Resolve blocked cards (multi-pass handles dependency chains in any order).
    if blocked_cards:
        # Compute initial expected per blocked card
        blocked_expected = {
            card.id: history.expected_seconds(
                lane_slug, profile.name, profile.default_eta_seconds
            )
            for card, lane_slug, profile, _ in blocked_cards
        }
        for _ in range(len(blocked_cards)):
            changed = False
            for card, _lane_slug, _profile, blockers in blocked_cards:
                dep_wait = max(
                    (known_remaining.get(b, 0.0) for b in blockers), default=0.0
                )
                finish_in = dep_wait + blocked_expected[card.id]
                prev = known_remaining.get(card.id)
                if prev is None or abs(finish_in - prev) > 1e-6:
                    known_remaining[card.id] = finish_in
                    changed = True
            if not changed:
                break

        for card, _lane_slug, _profile, blockers in blocked_cards:
            finish_in = known_remaining[card.id]
            note = f"Waiting on {', '.join(blockers[:3])}"
            estimates[card.id] = EtaEstimate(
                eta=format_utc(now_utc + timedelta(seconds=finish_in)),
                eta_status="queued",
                eta_note=sanitize_eta_note(note),
                remaining_seconds=finish_in,
            )

    return estimates
