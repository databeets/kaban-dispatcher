"""Activity tracking: ActivityTracker, Process hook, agy step_update, mtime."""

import asyncio
import json
import os
import sys
import threading
import time
from pathlib import Path

from kaban_dispatcher.activity import (
    ActivityTracker,
    latest_activity_mtime,
    sanitize_step_summary,
)
from kaban_dispatcher.adapters.antigravity import _ResultCapture
from kaban_dispatcher.adapters.opencode import _OpenCodeCapture
from kaban_dispatcher.adapters.pi import _PiCapture
from kaban_dispatcher.process import Process
from tests.conftest import make_token
from tests.test_worktree import init_repo


def test_activity_tracker_bytes_steps_and_snapshot() -> None:
    tracker = ActivityTracker(started_mono=100.0)
    snap0 = tracker.snapshot(now_mono=110.0)
    assert snap0.elapsed_s == 10.0
    assert snap0.idle_s == 10.0
    assert snap0.bytes_received == 0
    assert snap0.step_count == 0
    assert snap0.last_step_summary is None

    tracker.record_bytes(0, now_mono=115.0)
    tracker.record_bytes(-5, now_mono=115.0)
    assert tracker.snapshot(now_mono=120.0).idle_s == 20.0

    tracker.record_bytes(128, now_mono=125.0)
    snap1 = tracker.snapshot(now_mono=130.0)
    assert snap1.elapsed_s == 30.0
    assert snap1.idle_s == 5.0
    assert snap1.bytes_received == 128

    tracker.record_step(42, "Step 42 · edit_file", now_mono=140.0)
    snap2 = tracker.snapshot(now_mono=145.0)
    assert snap2.elapsed_s == 45.0
    assert snap2.idle_s == 5.0
    assert snap2.step_count == 42
    assert snap2.last_step_summary == "Step 42 · edit_file"

    # Duplicate step index updates idle/summary without going backwards.
    tracker.record_step(42, "Step 42 · edit_file done", now_mono=150.0)
    assert tracker.step_count == 42
    assert tracker.last_step_summary == "Step 42 · edit_file done"


def test_activity_summary_sanitizes_tokens_newlines_and_length() -> None:
    token = make_token()
    raw = f"Step 1\nwith {token}\t" + ("x" * 120)
    cleaned = sanitize_step_summary(raw)
    assert token not in cleaned
    assert "kaban_[hidden]" in cleaned
    assert "\n" not in cleaned and "\t" not in cleaned
    assert len(cleaned) <= 80


def test_activity_tracker_thread_safety() -> None:
    tracker = ActivityTracker(started_mono=0.0)

    def worker(idx: int) -> None:
        for step in range(50):
            tracker.record_bytes(10, now_mono=float(step + 1))
            tracker.record_step(
                step + 1, f"worker {idx} step {step + 1}", now_mono=50.0
            )

    threads = [threading.Thread(target=worker, args=(i,)) for i in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    snap = tracker.snapshot(now_mono=60.0)
    assert snap.bytes_received == 8 * 50 * 10
    assert snap.step_count == 50
    assert snap.idle_s == 10.0


def test_process_on_activity_combined_and_split_modes(tmp_path: Path) -> None:
    async def main() -> None:
        # Combined pipe mode
        tracker_combined = ActivityTracker()
        proc1 = await Process.start(
            [
                sys.executable,
                "-c",
                "import sys; sys.stdout.write('hello\\n'); sys.stderr.write('err\\n')",
            ],
            tmp_path,
            dict(os.environ),
            tmp_path / "combined.log",
            4096,
            lambda: None,
            on_activity=tracker_combined.record_bytes,
        )
        info1 = await proc1.wait()
        await proc1.wait_output(2.0)
        assert info1.exit_status == 0
        assert tracker_combined.bytes_received >= len(b"hello\nerr\n")

        # Split pipe mode (stdout_file + stderr) with callback exception swallowed
        seen: list[int] = []

        def flaky_activity(n: int) -> None:
            seen.append(n)
            if len(seen) == 1:
                raise RuntimeError("callback boom")

        proc2 = await Process.start(
            [
                sys.executable,
                "-c",
                "import sys; sys.stdout.write('out-1\\n'); sys.stdout.flush(); "
                "sys.stderr.write('err-2\\n'); sys.stderr.flush()",
            ],
            tmp_path,
            dict(os.environ),
            tmp_path / "split.log",
            4096,
            lambda: None,
            stdout_file=tmp_path / "stdout.json",
            on_activity=flaky_activity,
        )
        info2 = await proc2.wait()
        await proc2.wait_output(2.0)
        assert info2.exit_status == 0
        assert sum(seen) >= len(b"out-1\nerr-2\n")
        assert (tmp_path / "stdout.json").read_text() == "out-1\n"

    asyncio.run(main())


def test_antigravity_result_capture_parses_step_updates_and_result() -> None:
    tracker = ActivityTracker(started_mono=10.0)
    capture = _ResultCapture(activity=tracker)

    capture.feed(json.dumps({"event": "init", "conversation_id": "c1"}).encode())
    assert tracker.step_count == 0

    capture.feed(
        json.dumps(
            {
                "event": "step_update",
                "step_update": {
                    "step_index": 42,
                    "step_type": "tool_call",
                    "tool_name": "edit_file",
                    "state": "RUNNING",
                },
            }
        ).encode()
    )
    assert tracker.step_count == 42
    assert tracker.last_step_summary == "Step 42 · edit_file"

    capture.feed(
        json.dumps(
            {
                "event": "step_update",
                "step_update": {
                    "step_index": 43,
                    "step_type": "agent",
                    "tool_name": "",
                    "state": "RUNNING",
                },
            }
        ).encode()
    )
    assert tracker.step_count == 43
    assert tracker.last_step_summary == "Step 43 · agent"

    # Malformed lines and non-JSON lines never break capture
    capture.feed(b"not json at all")
    capture.feed(b'{"event": "step_update", "step_update": "weird"}')

    # Result extraction still works
    result_payload = {"status": "SUCCESS", "response": "All done."}
    capture.feed(json.dumps({"event": "result", "result": result_payload}).encode())
    assert capture.latest() == result_payload


def test_opencode_capture_updates_activity_tracker() -> None:
    tracker = ActivityTracker(started_mono=10.0)
    capture = _OpenCodeCapture(activity=tracker)

    capture.feed(
        json.dumps(
            {
                "type": "step_start",
                "timestamp": 1,
                "sessionID": "s1",
                "part": {"type": "step-start"},
            }
        ).encode()
    )
    assert tracker.step_count == 1
    assert tracker.last_step_summary == "Step 1 · working"

    capture.feed(
        json.dumps(
            {
                "type": "tool_use",
                "timestamp": 2,
                "sessionID": "s1",
                "part": {
                    "type": "tool",
                    "tool": "edit",
                    "state": {"status": "completed", "title": "Edit file"},
                },
            }
        ).encode()
    )
    assert tracker.step_count == 1
    assert tracker.last_step_summary == "Step 1 · edit"

    capture.feed(
        json.dumps({"type": "retry", "timestamp": 3, "sessionID": "s1"}).encode()
    )
    assert tracker.step_count == 1
    assert tracker.last_step_summary == "Step 1 · retry"


def test_pi_capture_updates_activity_tracker() -> None:
    tracker = ActivityTracker(started_mono=10.0)
    capture = _PiCapture(activity=tracker)

    capture.feed(json.dumps({"type": "turn_start"}).encode())
    assert tracker.step_count == 1
    assert tracker.last_step_summary == "Step 1 · thinking"

    capture.feed(
        json.dumps(
            {
                "type": "tool_execution_start",
                "toolCallId": "tc1",
                "toolName": "edit",
                "args": {"path": "foo.py"},
            }
        ).encode()
    )
    assert tracker.step_count == 1
    assert tracker.last_step_summary == "Step 1 · edit"

    capture.feed(json.dumps({"type": "auto_retry_start", "attempt": 1}).encode())
    assert tracker.step_count == 1
    assert tracker.last_step_summary == "Step 1 · retry"

    capture.feed(json.dumps({"type": "compaction_start"}).encode())
    assert tracker.step_count == 1
    assert tracker.last_step_summary == "Step 1 · compacting"


def test_latest_activity_mtime_ignores_initial_and_detects_writes(
    tmp_path: Path,
) -> None:
    repo = init_repo(tmp_path / "repo")
    out_log = tmp_path / "output.log"
    out_log.write_bytes(b"")
    start_wall = time.time() + 0.05

    # Untouched empty output.log and repo at start -> None
    assert latest_activity_mtime(out_log, repo, after_wall=start_wall) is None

    # Touch a file inside repo with a newer mtime -> detected
    edited = repo / "work.txt"
    edited.write_text("changed\n")
    future = start_wall + 5.0
    os.utime(edited, (future, future))
    found = latest_activity_mtime(out_log, repo, after_wall=start_wall)
    assert found is not None and abs(found - future) < 0.01

    # Writing non-empty bytes to output.log with even newer mtime -> detected
    out_log.write_text("progress\n")
    newer = start_wall + 10.0
    os.utime(out_log, (newer, newer))
    found2 = latest_activity_mtime(out_log, repo, after_wall=start_wall)
    assert found2 is not None and abs(found2 - newer) < 0.01
