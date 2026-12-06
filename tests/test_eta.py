"""ETA estimation: persistent rolling history, running states, and queue simulation."""

import stat
from datetime import UTC, datetime, timedelta
from pathlib import Path

from kaban_dispatcher.config import Profile
from kaban_dispatcher.eta import (
    MAX_HISTORY_SAMPLES,
    EtaHistory,
    estimate_board_cards,
    estimate_running,
    fmt_dur,
    format_utc,
    parse_utc,
)
from kaban_dispatcher.model import Card, Lane, RunSummary, SkillRoute, Workflow
from tests.conftest import make_token

NOW = datetime(2026, 11, 29, 14, 0, 0, tzinfo=UTC)


def _profile(
    name: str,
    *,
    max_parallel: int = 1,
    default_eta_seconds: float | None = None,
) -> Profile:
    return Profile(
        name=name,
        command=("echo",),
        reporter=f"agent:{name}",
        reporter_token_file=None,
        workdir=None,
        timeout=3600.0,
        max_parallel=max_parallel,
        output_limit=1_048_576,
        env={},
        default_eta_seconds=default_eta_seconds,
    )


def _workflow(*lanes: Lane) -> Workflow:
    return Workflow(
        lanes={lane.slug: lane for lane in lanes},
        dispatchers=("dispatcher",),
        outcomes={},
        fingerprint="fp",
    )


def _card(
    card_id: str,
    lane: str,
    *,
    depends_on: tuple[str, ...] = (),
    run: RunSummary | None = None,
    card_type: str | None = None,
    source: str | None = None,
) -> Card:
    return Card(
        id=card_id,
        board="build",
        lane=lane,
        lane_revision=1,
        depends_on=depends_on,
        run=run,
        ai_budget_usd=None,
        type=card_type,
        source=source,
    )


def test_eta_history_cold_start_defaults_and_override(tmp_path: Path) -> None:
    history = EtaHistory(tmp_path / "eta-history.json")
    for fast in ("propose", "plan", "review", "triage"):
        assert history.expected_seconds(fast, "p") == 360.0
    for build in ("implement", "build", "fix", "verify"):
        assert history.expected_seconds(build, "p") == 900.0
    assert history.expected_seconds("custom", "p") == 600.0
    assert history.expected_seconds("implement", "p", default_override=420.0) == 420.0


def test_eta_history_land_lane_default(tmp_path: Path) -> None:
    history = EtaHistory(tmp_path / "eta-history.json")
    assert history.expected_seconds("land", "p") == 300.0
    assert history.expected_seconds("land", "p", default_override=180.0) == 180.0


def test_eta_history_persistence_median_window_and_clamping(tmp_path: Path) -> None:
    path = tmp_path / "state" / "eta-history.json"
    history = EtaHistory(path)

    # Invalid values ignored
    history.record("work", "coder", 0.0)
    history.record("work", "coder", -10.0)
    history.record("work", "coder", float("nan"))
    assert not path.exists()

    # Record 25 samples -> keeps rolling window of last 20
    for i in range(1, 26):
        history.record("work", "coder", float(i * 100))

    assert path.exists()
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    samples = history.samples("work", "coder")
    assert len(samples) == MAX_HISTORY_SAMPLES
    assert samples[0] == 600.0 and samples[-1] == 2500.0

    # Reload from disk
    reloaded = EtaHistory(path)
    # Median of [600, 700, ..., 2500] = (1500 + 1600) / 2 = 1550
    assert reloaded.expected_seconds("work", "coder", default_override=120.0) == 1550.0

    # Clamped at [30, 14400]
    reloaded.record("fast", "coder", 5.0)
    assert reloaded.expected_seconds("fast", "coder") == 30.0
    reloaded.record("huge", "coder", 99_999.0)
    assert reloaded.expected_seconds("huge", "coder") == 14_400.0


def test_eta_history_corrupt_file_is_ignored(tmp_path: Path) -> None:
    path = tmp_path / "eta-history.json"
    path.write_text("{corrupt json")
    history = EtaHistory(path)
    assert history.expected_seconds("plan", "coder") == 360.0


def test_estimate_running_states_and_sanitization() -> None:
    # On-track well before median
    est1 = estimate_running(
        NOW,
        elapsed_s=120.0,
        idle_s=5.0,
        expected_s=600.0,
        stall_threshold_s=300.0,
        step_summary="Step 4 · edit_file",
    )
    assert est1.eta_status == "on-track"
    assert est1.remaining_seconds == 480.0
    assert est1.eta == format_utc(NOW + timedelta(seconds=480))
    assert est1.eta_note == "Step 4 · edit_file (2m elapsed)"

    # On-track without step summary
    est1b = estimate_running(
        NOW,
        elapsed_s=60.0,
        idle_s=10.0,
        expected_s=600.0,
        stall_threshold_s=300.0,
        step_summary=None,
    )
    assert est1b.eta_status == "on-track"
    assert est1b.eta_note == "Active · 1m elapsed"

    # Approaching median (between 85% and 100%) stays on-track with asymptotic tail
    est2 = estimate_running(
        NOW,
        elapsed_s=540.0,
        idle_s=5.0,
        expected_s=600.0,
        stall_threshold_s=300.0,
    )
    assert est2.eta_status == "on-track"
    assert est2.remaining_seconds >= 90.0

    # Over median -> delayed, smooth asymptotic tail >= 90s
    est3 = estimate_running(
        NOW,
        elapsed_s=900.0,
        idle_s=5.0,
        expected_s=600.0,
        stall_threshold_s=300.0,
    )
    assert est3.eta_status == "delayed"
    assert est3.remaining_seconds >= 90.0
    assert est3.eta_note is not None and "Running longer than typical" in est3.eta_note

    # Stuck when both idle and elapsed >= stall_threshold
    token = make_token()
    est4 = estimate_running(
        NOW,
        elapsed_s=360.0,
        idle_s=310.0,
        expected_s=600.0,
        stall_threshold_s=300.0,
        step_summary=f"Step 9 · {token}\n" + ("y" * 250),
    )
    assert est4.eta_status == "stuck"
    assert est4.remaining_seconds == 150.0  # max(120, 600 * 0.25)
    assert est4.eta_note is not None
    assert "No activity for" in est4.eta_note
    assert token not in est4.eta_note
    assert "\n" not in est4.eta_note
    assert len(est4.eta_note) <= 200

    # Recovery: once idle drops below stall_threshold, no longer stuck
    est5 = estimate_running(
        NOW,
        elapsed_s=380.0,
        idle_s=2.0,
        expected_s=600.0,
        stall_threshold_s=300.0,
        step_summary="Step 10 · run_command",
    )
    assert est5.eta_status == "on-track"


def test_estimate_board_cards_five_slot_queue_and_blocked(tmp_path: Path) -> None:
    history = EtaHistory(tmp_path / "eta-history.json")
    history.record("implement", "coder", 300.0)
    history.record("review", "reviewer", 120.0)

    wf = _workflow(
        Lane("todo", "queue", None, None),
        Lane("implement", "agent", "impl", "coder"),
        Lane("review", "agent", "rev", "reviewer"),
        Lane("gate", "gate", None, None),
        Lane("done", "done", None, None),
    )
    profiles = {
        "coder": _profile("coder", max_parallel=5),
        "reviewer": _profile("reviewer", max_parallel=2),
    }

    # 5 running cards on coder (remaining 60, 120, 180, 240, 300)
    running_cards = [_card(f"task-{i:04d}", "implement") for i in range(1, 6)]
    running_estimates = {f"task-{i:04d}": ("coder", float(i * 60)) for i in range(1, 6)}
    # 3 queued ready cards in implement, 1 blocked card depending on task-0006,
    # 1 card in non-agent gate lane, 1 card in done lane
    queued_cards = [
        _card("task-0006", "implement"),
        _card("task-0007", "implement"),
        _card("task-0008", "implement"),
        _card("task-0009", "implement", depends_on=("task-0006", "task-0002")),
        _card("task-0010", "gate"),
        _card("task-0011", "done"),
        _card("task-0012", "todo"),
    ]

    estimates = estimate_board_cards(
        NOW,
        wf,
        [*running_cards, *queued_cards],
        running_estimates,
        max_runs=5,
        profiles=profiles,
        history=history,
    )

    # Non-agent lanes and running cards are NOT in queued estimates
    assert "task-0001" not in estimates
    assert "task-0010" not in estimates
    assert "task-0011" not in estimates
    assert "task-0012" not in estimates

    # Queued #1 takes slot freeing at 60s -> finishes at 360s
    assert estimates["task-0006"].eta_status == "queued"
    assert estimates["task-0006"].remaining_seconds == 360.0
    assert estimates["task-0006"].eta_note == "Queued #1 · starts in ~1m"

    # Queued #2 takes slot freeing at 120s -> finishes at 420s
    assert estimates["task-0007"].remaining_seconds == 420.0
    assert estimates["task-0007"].eta_note == "Queued #2 · starts in ~2m"

    # Queued #3 takes slot freeing at 180s -> finishes at 480s
    assert estimates["task-0008"].remaining_seconds == 480.0
    assert estimates["task-0008"].eta_note == "Queued #3 · starts in ~3m"

    # Blocked card waits for max(task-0006=360, task-0002=120) = 360 -> finishes at 660
    assert estimates["task-0009"].eta_status == "queued"
    assert estimates["task-0009"].remaining_seconds == 660.0
    assert estimates["task-0009"].eta_note == "Waiting on task-0006, task-0002"
    parsed = parse_utc(estimates["task-0009"].eta or "")
    assert parsed == NOW + timedelta(seconds=660)


def test_estimate_board_cards_paired_profile_and_global_slots(tmp_path: Path) -> None:
    """Profile A busy should not steal a free global slot from Profile B."""
    history = EtaHistory(tmp_path / "eta-history.json")
    wf = _workflow(
        Lane("a", "agent", "s", "pa"),
        Lane("b", "agent", "s", "pb"),
    )
    profiles = {
        "pa": _profile("pa", max_parallel=1, default_eta_seconds=100.0),
        "pb": _profile("pb", max_parallel=2, default_eta_seconds=200.0),
    }
    cards = [
        _card("task-0001", "a"),  # running on pa (rem=100)
        _card("task-0002", "a"),  # queued on pa -> must wait 100s for pa slot
        _card("task-0003", "b"),  # queued on pb -> free global + pb slot -> wait 0s!
    ]
    estimates = estimate_board_cards(
        NOW,
        wf,
        cards,
        {"task-0001": ("pa", 100.0)},
        max_runs=2,
        profiles=profiles,
        history=history,
    )
    assert estimates["task-0002"].remaining_seconds == 200.0
    assert estimates["task-0003"].remaining_seconds == 200.0
    assert estimates["task-0003"].eta_note == f"Queued #2 · est. {fmt_dur(200.0)}"


def test_estimate_board_cards_uses_skills_by_type_effective_runner(
    tmp_path: Path,
) -> None:
    history = EtaHistory(tmp_path / "eta-history.json")
    history.record("work", "amy-worker", 120.0)
    history.record("work", "amy-untrusted", 60.0)
    wf = _workflow(
        Lane(
            "work",
            "agent",
            "amy-process",
            "amy-worker",
            skills_by_type=(
                ("slack-amy", SkillRoute("amy-slack-intake", None)),
                (
                    "inbox:email",
                    SkillRoute("amy-untrusted-triage", "amy-untrusted"),
                ),
                ("external", SkillRoute("ext-skill", "other-host")),
            ),
        )
    )
    profiles = {
        "amy-worker": _profile("amy-worker", max_parallel=1),
        "amy-untrusted": _profile("amy-untrusted", max_parallel=1),
    }
    cards = [
        _card("task-0001", "work", card_type="slack-amy"),
        _card("task-0002", "work", card_type="inbox:email"),
        _card("task-0003", "work", card_type="external"),
        _card("task-0004", "work", card_type=None),
    ]
    estimates = estimate_board_cards(
        NOW,
        wf,
        cards,
        {},
        max_runs=4,
        profiles=profiles,
        history=history,
    )
    # task-0003 routes to unserved `other-host` and is skipped.
    assert "task-0003" not in estimates
    # task-0001 uses amy-worker (120s); task-0002 uses amy-untrusted (60s).
    assert estimates["task-0001"].remaining_seconds == 120.0
    assert estimates["task-0002"].remaining_seconds == 60.0
    # task-0004 falls back to amy-worker, so it waits 120s behind task-0001 -> 240s.
    assert estimates["task-0004"].remaining_seconds == 240.0


def test_estimate_board_cards_with_default_runner_and_outside_text(
    tmp_path: Path,
) -> None:
    history = EtaHistory(tmp_path / "eta-history.json")
    history.record("work", "default", 150.0)
    history.record("work", "outside-text", 90.0)
    wf = _workflow(Lane("work", "agent", None, "unconfigured-host"))
    profiles = {
        "default": _profile("default", max_parallel=1),
        "outside-text": _profile("outside-text", max_parallel=1),
    }
    cards = [
        _card("task-0001", "work"),
        _card("task-0002", "work", card_type="slack-amy"),
        _card(
            "task-0003",
            "work",
            card_type="duty:morning",
            source="https://calendar.example.com/e/1",
        ),
    ]
    estimates = estimate_board_cards(
        NOW,
        wf,
        cards,
        {},
        max_runs=4,
        profiles=profiles,
        history=history,
        default_runner="default",
    )
    # task-0001 runs first on default (150s); task-0003 is a duty -> default (300s);
    # task-0002 routes to outside-text (90s) independently.
    assert estimates["task-0001"].remaining_seconds == 150.0
    assert estimates["task-0002"].remaining_seconds == 90.0
    assert estimates["task-0003"].remaining_seconds == 300.0
