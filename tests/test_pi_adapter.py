"""Headless Pi adapter: config, NDJSON streaming, exit-0 failures, cost & worktrees."""

import asyncio
import io
import json
import os
import stat
import sys
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest

from kaban_dispatcher.activity import ActivityTracker
from kaban_dispatcher.adapters.base import ExitInfo, StartFailed
from kaban_dispatcher.adapters.command import command_env
from kaban_dispatcher.adapters.pi import (
    PiAdapter,
    _PiCapture,
    build_argv,
    build_pi_prompt,
    parse_pi_output,
)
from kaban_dispatcher.adapters.router import AdapterRouter
from kaban_dispatcher.config import ConfigError, load_config, settings_json
from kaban_dispatcher.log import Log
from kaban_dispatcher.rundir import create_run_dir
from kaban_dispatcher.worktree import WorktreeInfo
from tests.conftest import Folder, make_token, toml_text, wait_for
from tests.fake_kaban import FakeKaban, workflow_w
from tests.test_adapter import context
from tests.test_worktree import git, init_repo

FAKE_PI_SCRIPT = """\
import json
import os
import subprocess
import sys
import urllib.request
from pathlib import Path

mode = os.environ.get("FAKE_PI_MODE", "success")


def emit(obj):
    print(json.dumps(obj), flush=True)


def emit_session():
    emit({
        "type": "session",
        "version": 3,
        "id": "pi_ses_001",
        "timestamp": "2026-11-30T00:00:00Z",
        "cwd": os.getcwd(),
    })


def emit_assistant_end(text, stop_reason, cost, error_message=None):
    content = [{"type": "text", "text": text}] if text else []
    msg = {
        "role": "assistant",
        "content": content,
        "usage": {"cost": {"total": cost}},
        "stopReason": stop_reason,
    }
    if error_message is not None:
        msg["errorMessage"] = error_message
    emit({"type": "message_end", "message": msg})
    # Also emit turn_end with embedded message to verify cost is NOT double-counted.
    emit({"type": "turn_end", "message": msg, "toolResults": []})


record_dir = os.environ.get("FAKE_PI_RECORD")
if record_dir:
    card_tag = os.environ.get("KABAN_CARD", "x")
    rec_path = Path(record_dir) / f"call-{card_tag}-{os.getpid()}.json"
    rec_path.write_text(json.dumps({
        "argv": sys.argv[1:],
        "cwd": os.getcwd(),
        "home": os.environ.get("HOME"),
        "env": {k: v for k, v in os.environ.items() if k.startswith("KABAN_")},
    }))

if os.environ.get("FAKE_PI_STDERR"):
    sys.stderr.write(os.environ["FAKE_PI_STDERR"] + "\\n")
    sys.stderr.flush()

if os.environ.get("FAKE_PI_COMMIT"):
    fname = os.environ["FAKE_PI_COMMIT"]
    Path(fname).write_text(f"by {os.environ.get('KABAN_CARD', '')}\\n")
    subprocess.run(["git", "add", fname], check=True, stdout=subprocess.DEVNULL)
    subprocess.run(
        ["git", "commit", "-m", f"work on {fname}"],
        check=True,
        stdout=subprocess.DEVNULL,
    )

if mode == "self-needs-input":
    url = (
        f"{os.environ['KABAN_URL']}/api/v1/boards/{os.environ['KABAN_BOARD']}"
        f"/cards/{os.environ['KABAN_CARD']}/runs/{os.environ['KABAN_RUN']}/report"
    )
    body = json.dumps({
        "actor": os.environ["KABAN_ACTOR"],
        "state": "needs-input",
        "question": "Which model should run locally?",
        "note": "Need local model confirmation.",
    }).encode()
    headers = {"Content-Type": "application/json"}
    if os.environ.get("KABAN_TOKEN"):
        headers["Authorization"] = f"Bearer {os.environ['KABAN_TOKEN']}"
    req = urllib.request.Request(url, data=body, headers=headers, method="POST")
    with urllib.request.urlopen(req, timeout=5) as resp:
        resp.read()
    emit_session()
    emit({"type": "agent_start"})
    emit({"type": "turn_start"})
    emit_assistant_end("Asked user.", "stop", 0.015)
    emit({"type": "agent_settled", "aborted": False})
    sys.exit(0)

if mode == "exit0-error":
    # Real pi --mode json quirk: exits 0 even when stopReason == "error".
    emit_session()
    emit({"type": "agent_start"})
    emit({"type": "turn_start"})
    emit_assistant_end("", "toolUse", 0.012)
    emit({"type": "turn_start"})
    emit_assistant_end("", "error", 0.005, error_message="Provider rate limit reached")
    emit({"type": "agent_settled", "aborted": False})
    sys.exit(0)

if mode == "exit0-aborted":
    # Real pi --mode json quirk: exits 0 when agent_settled.aborted == True.
    emit_session()
    emit({"type": "agent_start"})
    emit({"type": "turn_start"})
    emit_assistant_end("Stopped early", "stop", 0.008)
    emit({"type": "agent_settled", "aborted": True})
    sys.exit(0)

if mode == "startup-crash":
    sys.stderr.write("fatal: failed to start pi runtime\\n")
    sys.stderr.flush()
    sys.exit(2)

if mode == "bad-chars":
    raw_resp = "done\\x00\\x07\\x1b[32m\\tpart1\\npart2 " + ("z" * 4500)
    emit_session()
    emit({"type": "agent_start"})
    emit({"type": "turn_start"})
    emit_assistant_end(raw_resp, "stop", 0.019)
    emit({"type": "agent_settled", "aborted": False})
    sys.exit(0)

flood = int(os.environ.get("FAKE_PI_FLOOD_LINES", "0"))
if flood > 0:
    pad = "x" * 120
    emit_session()
    emit({"type": "agent_start"})
    for i in range(flood):
        emit({"type": "turn_start"})
        emit({
            "type": "tool_execution_start",
            "toolCallId": f"tc-{i}",
            "toolName": "read",
            "args": {"path": pad},
        })
        emit({"type": "tool_execution_end", "toolCallId": f"tc-{i}"})
        emit_assistant_end("", "toolUse", 0.001)
    response_text = os.environ.get("FAKE_PI_RESPONSE", "Result after heavy streaming.")
    emit({"type": "turn_start"})
    emit_assistant_end(response_text, "stop", 0.005)
    emit({"type": "agent_settled", "aborted": False})
    sys.exit(0)

response_text = os.environ.get("FAKE_PI_RESPONSE", "Implemented changes cleanly.")
if os.environ.get("FAKE_PI_RESPONSE_LEN"):
    response_text = "A" * int(os.environ["FAKE_PI_RESPONSE_LEN"])

emit_session()
emit({"type": "agent_start"})
emit({"type": "turn_start"})
emit({
    "type": "tool_execution_start",
    "toolCallId": "tc-1",
    "toolName": "edit",
    "args": {"path": "file.py"},
})
emit({"type": "tool_execution_end", "toolCallId": "tc-1"})
emit_assistant_end("", "toolUse", 0.015)
emit({"type": "turn_start"})
emit_assistant_end(response_text, "stop", 0.027)
emit({"type": "agent_settled", "aborted": False})
sys.exit(0)
"""


def write_fake_pi(folder: Path, name: str = "fake-pi") -> Path:
    path = folder / name
    path.write_text(f"#!{sys.executable}\n{FAKE_PI_SCRIPT}")
    path.chmod(0o755)
    return path


# -- config validation & serialization ----------------------------------------


def test_pi_config_defaults_and_settings_json(tmp_path: Path) -> None:
    (tmp_path / "skills").mkdir()
    repos_dir = tmp_path / "repos"
    repo = init_repo(repos_dir / "demo")
    cfg = tmp_path / "dispatcher.toml"
    cfg.write_text(
        'actor = "dispatcher"\n'
        "[profiles.pi]\n"
        'adapter = "pi"\n'
        'reporter = "agent:pi"\n'
        'provider = "ollama"\n'
        'model = "qwen3-coder:32b"\n'
        'effort = "off"\n'
        'allowed_tools = ["read", "grep", "find", "ls"]\n'
        "offline = true\n"
        "approve = true\n"
        'repos_dir = "repos"\n'
        "worktree = true\n"
        'base_branch = "main"\n'
        'cleanup_worktree = "on-done"\n'
        "[profiles.pi.repos]\n"
        '"org/demo" = "repos/demo"\n'
        "[profiles.cmd]\n"
        f'command = ["{sys.executable}"]\n'
        'reporter = "agent:cmd"\n'
    )
    settings, _ = load_config(cfg)
    p = settings.profiles["pi"]
    assert p.adapter == "pi"
    assert p.command == ("pi",)
    assert p.provider == "ollama"
    assert p.model == "qwen3-coder:32b"
    assert p.effort == "off"
    assert p.allowed_tools == ("read", "grep", "find", "ls")
    assert p.offline is True
    assert p.approve is True
    assert p.repos_dir == repos_dir
    assert p.repos == {"org/demo": repo}
    assert p.worktree is True
    assert p.base_branch == "main"
    assert p.cleanup_worktree == "on-done"

    serialized = settings_json(settings)["profiles"]["pi"]
    assert serialized["adapter"] == "pi"
    assert serialized["command"] == ["pi"]
    assert serialized["provider"] == "ollama"
    assert serialized["model"] == "qwen3-coder:32b"
    assert serialized["effort"] == "off"
    assert serialized["allowed_tools"] == ["read", "grep", "find", "ls"]
    assert serialized["offline"] is True
    assert serialized["approve"] is True
    assert serialized["repos"] == {"org/demo": str(repo)}
    for excluded in (
        "permission_mode",
        "max_budget_usd",
        "mode",
        "sandbox",
        "skip_permissions",
        "agent",
        "server_url",
    ):
        assert excluded not in serialized

    # Command profile serialization remains exact (no adapter-specific keys).
    cmd_serialized = settings_json(settings)["profiles"]["cmd"]
    assert "adapter" not in cmd_serialized
    assert "provider" not in cmd_serialized
    assert "offline" not in cmd_serialized
    assert "approve" not in cmd_serialized

    # Every serialized key is also documented in README.md.
    readme = (Path(__file__).parent.parent / "README.md").read_text()
    for key in serialized:
        assert f"{key} = " in readme or f"`{key}`" in readme, key


def test_pi_minimal_defaults_and_all_effort_levels(tmp_path: Path) -> None:
    (tmp_path / "skills").mkdir()
    cfg = tmp_path / "dispatcher.toml"
    cfg.write_text(
        'actor = "dispatcher"\n[profiles.pi]\nadapter = "pi"\nreporter = "agent:pi"\n'
    )
    settings, _ = load_config(cfg)
    p = settings.profiles["pi"]
    assert p.command == ("pi",)
    assert p.provider is None
    assert p.model is None
    assert p.effort is None
    assert p.allowed_tools == ()
    assert p.offline is False
    assert p.approve is False
    assert p.worktree is True
    assert p.cleanup_worktree == "on-done"

    for effort in ("off", "minimal", "low", "medium", "high", "xhigh", "max"):
        cfg.write_text(
            toml_text(
                {
                    "actor": "dispatcher",
                    "profiles": {
                        "pi": {
                            "adapter": "pi",
                            "reporter": "agent:pi",
                            "effort": effort,
                        }
                    },
                }
            )
        )
        loaded, _ = load_config(cfg)
        assert loaded.profiles["pi"].effort == effort


@pytest.mark.parametrize(
    ("overrides", "expected_key"),
    [
        # provider without model is rejected by pi CLI -> enforce in config.
        ({"adapter": "pi", "provider": "anthropic"}, "profiles.p.provider"),
        # Invalid provider values.
        (
            {"adapter": "pi", "provider": "", "model": "m"},
            "profiles.p.provider",
        ),
        (
            {"adapter": "pi", "provider": "  openai", "model": "m"},
            "profiles.p.provider",
        ),
        (
            {"adapter": "pi", "provider": "a\nb", "model": "m"},
            "profiles.p.provider",
        ),
        (
            {"adapter": "pi", "provider": "-bad", "model": "m"},
            "profiles.p.provider",
        ),
        (
            {"adapter": "pi", "provider": 123, "model": "m"},
            "profiles.p.provider",
        ),
        # Invalid offline / approve / effort / tools / worktree values.
        ({"adapter": "pi", "offline": "yes"}, "profiles.p.offline"),
        ({"adapter": "pi", "approve": 1}, "profiles.p.approve"),
        ({"adapter": "pi", "effort": "turbo"}, "profiles.p.effort"),
        ({"adapter": "pi", "allowed_tools": [""]}, "profiles.p.allowed_tools[0]"),
        ({"adapter": "pi", "worktree": "yes"}, "profiles.p.worktree"),
        ({"adapter": "pi", "base_branch": "-bad"}, "profiles.p.base_branch"),
        ({"adapter": "pi", "cleanup_worktree": "soon"}, "profiles.p.cleanup_worktree"),
        ({"adapter": "pi", "repos_dir": "missing"}, "profiles.p.repos_dir"),
        ({"adapter": "pi", "repos": {"a/b": "missing"}}, "profiles.p.repos.a/b"),
        # Cross-adapter rejections: Claude/Antigravity/OpenCode keys on pi.
        ({"adapter": "pi", "permission_mode": "auto"}, "profiles.p.permission_mode"),
        ({"adapter": "pi", "max_budget_usd": 5.0}, "profiles.p.max_budget_usd"),
        ({"adapter": "pi", "mode": "auto"}, "profiles.p.mode"),
        ({"adapter": "pi", "sandbox": True}, "profiles.p.sandbox"),
        ({"adapter": "pi", "skip_permissions": True}, "profiles.p.skip_permissions"),
        ({"adapter": "pi", "agent": "build"}, "profiles.p.agent"),
        (
            {"adapter": "pi", "server_url": "http://127.0.0.1:4096"},
            "profiles.p.server_url",
        ),
        # Cross-adapter rejections: Pi-only keys on other adapters.
        ({"adapter": "command", "provider": "anthropic"}, "profiles.p.provider"),
        ({"adapter": "command", "offline": True}, "profiles.p.offline"),
        ({"adapter": "command", "approve": True}, "profiles.p.approve"),
        (
            {"adapter": "claude", "provider": "anthropic", "model": "m"},
            "profiles.p.provider",
        ),
        ({"adapter": "claude", "offline": True}, "profiles.p.offline"),
        ({"adapter": "claude", "approve": True}, "profiles.p.approve"),
        ({"adapter": "claude", "effort": "off"}, "profiles.p.effort"),
        ({"adapter": "claude", "effort": "minimal"}, "profiles.p.effort"),
        (
            {"adapter": "antigravity", "provider": "google", "model": "m"},
            "profiles.p.provider",
        ),
        ({"adapter": "antigravity", "offline": True}, "profiles.p.offline"),
        ({"adapter": "antigravity", "approve": True}, "profiles.p.approve"),
        ({"adapter": "antigravity", "effort": "off"}, "profiles.p.effort"),
        (
            {"adapter": "opencode", "provider": "anthropic", "model": "m"},
            "profiles.p.provider",
        ),
        ({"adapter": "opencode", "offline": True}, "profiles.p.offline"),
        ({"adapter": "opencode", "approve": True}, "profiles.p.approve"),
        ({"adapter": "opencode", "effort": "minimal"}, "profiles.p.effort"),
    ],
)
def test_pi_config_validation_errors(
    tmp_path: Path, overrides: dict[str, Any], expected_key: str
) -> None:
    (tmp_path / "skills").mkdir(exist_ok=True)
    profile: dict[str, Any] = {"reporter": "agent:p"}
    if overrides.get("adapter") == "command":
        profile["command"] = [sys.executable]
    profile.update(overrides)
    path = tmp_path / "dispatcher.toml"
    path.write_text(toml_text({"actor": "dispatcher", "profiles": {"p": profile}}))
    with pytest.raises(ConfigError) as caught:
        load_config(path)
    assert caught.value.key == expected_key


# -- argv, prompt safety & environment ----------------------------------------


def test_build_argv_flags_variants_and_safe_prompt(tmp_path: Path) -> None:
    (tmp_path / "skills").mkdir()
    fake = write_fake_pi(tmp_path)
    cfg = tmp_path / "dispatcher.toml"
    cfg.write_text(
        toml_text(
            {
                "actor": "dispatcher",
                "profiles": {
                    "full": {
                        "adapter": "pi",
                        "command": [str(fake)],
                        "reporter": "agent:full",
                        "provider": "anthropic",
                        "model": "claude-sonnet-4-6",
                        "effort": "high",
                        "allowed_tools": ["read", "grep", "find", "ls"],
                        "offline": True,
                        "approve": True,
                        "worktree": False,
                    },
                    "minimal": {
                        "adapter": "pi",
                        "command": [str(fake)],
                        "reporter": "agent:m",
                        "worktree": False,
                    },
                },
            }
        )
    )
    settings, _ = load_config(cfg)
    run_dir = tmp_path / "run1"
    wt = WorktreeInfo(
        repo=tmp_path / "repo",
        worktree=tmp_path / "wt",
        branch="kaban/build/task-0007/r1",
    )
    ctx = context(
        run_dir,
        profile=settings.profiles["full"],
        card_json={"id": "task-0007", "title": "@weird title", "repo": "org/demo"},
    )
    argv = build_argv(ctx, settings.config_dir, wt, wt.worktree)
    assert argv[0] == str(fake)
    assert argv[argv.index("--mode") + 1] == "json"
    assert "--no-session" in argv
    assert argv[argv.index("--provider") + 1] == "anthropic"
    assert argv[argv.index("--model") + 1] == "claude-sonnet-4-6"
    assert argv[argv.index("--thinking") + 1] == "high"
    assert argv[argv.index("--tools") + 1] == "read,grep,find,ls"
    assert "--offline" in argv
    assert "--approve" in argv
    sys_prompt = argv[argv.index("--append-system-prompt") + 1]
    assert "running non-interactively under kaban-dispatcher" in sys_prompt
    assert str(wt.worktree) in sys_prompt
    assert wt.branch in sys_prompt
    assert not Path(sys_prompt).exists()
    assert argv[-2] == "--"

    prompt = argv[-1]
    assert not prompt.startswith("@")
    assert "Work on Kaban card task-0007 (@weird title)" in prompt
    assert str(run_dir / "skill.md") in prompt
    assert build_pi_prompt(ctx) == prompt

    # Minimal profile omits all optional flags.
    ctx_min = context(run_dir, profile=settings.profiles["minimal"])
    argv_min = build_argv(ctx_min, settings.config_dir, None, tmp_path)
    assert argv_min[argv_min.index("--mode") + 1] == "json"
    assert "--no-session" in argv_min
    assert "--append-system-prompt" in argv_min
    assert argv_min[-2] == "--"
    assert not argv_min[-1].startswith("@")
    for flag in (
        "--provider",
        "--model",
        "--thinking",
        "--tools",
        "--offline",
        "--approve",
    ):
        assert flag not in argv_min

    # command_env preserves HOME for Pi config/auth under ~/.pi/agent.
    env = command_env({"PATH": "/usr/bin", "HOME": "/example/home"}, ctx_min)
    assert env["HOME"] == "/example/home"

    # yolo passes --approve (same as approve=True) to trust project-local files.
    min_prof = settings.profiles["minimal"]
    ctx_yolo = context(run_dir, profile=replace(min_prof, yolo=True))
    argv_yolo = build_argv(ctx_yolo, settings.config_dir, None, tmp_path)
    assert "--approve" in argv_yolo
    assert argv_yolo.count("--approve") == 1

    ctx_both = context(run_dir, profile=replace(min_prof, yolo=True, approve=True))
    argv_both = build_argv(ctx_both, settings.config_dir, None, tmp_path)
    assert argv_both.count("--approve") == 1


# -- NDJSON capture, activity tracking & parsing ------------------------------


def test_pi_capture_turns_tools_retries_and_no_double_cost() -> None:
    tracker = ActivityTracker(started_mono=10.0)
    capture = _PiCapture(activity=tracker)

    capture.feed(b"not json at all")
    capture.feed(json.dumps({"type": "unknown_event", "data": 1}).encode())
    assert not capture.summary().saw_event
    assert tracker.step_count == 0

    capture.feed(
        json.dumps(
            {
                "type": "session",
                "version": 3,
                "id": "s1",
                "timestamp": "2026-11-30T00:00:00Z",
                "cwd": "/tmp",
            }
        ).encode()
    )
    capture.feed(json.dumps({"type": "agent_start"}).encode())
    assert capture.summary().saw_event is True
    assert tracker.step_count == 0

    capture.feed(json.dumps({"type": "turn_start"}).encode())
    assert tracker.step_count == 1
    assert tracker.last_step_summary == "Step 1 · thinking"

    capture.feed(
        json.dumps(
            {
                "type": "tool_execution_start",
                "toolCallId": "tc1",
                "toolName": "bash",
                "args": {"command": "pytest"},
            }
        ).encode()
    )
    assert tracker.step_count == 1
    assert tracker.last_step_summary == "Step 1 · bash"

    capture.feed(
        json.dumps(
            {"type": "tool_execution_update", "toolCallId": "tc1", "output": "ok"}
        ).encode()
    )
    capture.feed(
        json.dumps({"type": "tool_execution_end", "toolCallId": "tc1"}).encode()
    )

    msg1 = {
        "role": "assistant",
        "content": [{"type": "thinking", "thinking": "hmm"}],
        "usage": {"cost": {"total": 0.01}},
        "stopReason": "toolUse",
    }
    capture.feed(json.dumps({"type": "message_end", "message": msg1}).encode())
    # turn_end repeats the same message; must NOT double-count cost!
    capture.feed(json.dumps({"type": "turn_end", "message": msg1}).encode())
    # Non-assistant message_end must be ignored for cost/text/stopReason.
    capture.feed(
        json.dumps(
            {
                "type": "message_end",
                "message": {
                    "role": "toolResult",
                    "content": [{"type": "text", "text": "tool output"}],
                    "usage": {"cost": {"total": 99.0}},
                    "stopReason": "error",
                },
            }
        ).encode()
    )

    capture.feed(json.dumps({"type": "compaction_start"}).encode())
    assert tracker.step_count == 1
    assert tracker.last_step_summary == "Step 1 · compacting"

    capture.feed(json.dumps({"type": "auto_retry_start", "attempt": 1}).encode())
    assert tracker.step_count == 1
    assert tracker.last_step_summary == "Step 1 · retry"

    capture.feed(json.dumps({"type": "turn_start"}).encode())
    assert tracker.step_count == 2
    assert tracker.last_step_summary == "Step 2 · thinking"

    msg2 = {
        "role": "assistant",
        "content": [{"type": "text", "text": "Implemented feature."}],
        "usage": {"cost": {"total": 0.02}},
        "stopReason": "stop",
    }
    capture.feed(json.dumps({"type": "message_end", "message": msg2}).encode())
    capture.feed(json.dumps({"type": "turn_end", "message": msg2}).encode())
    capture.feed(json.dumps({"type": "agent_end", "messages": [msg1, msg2]}).encode())
    capture.feed(json.dumps({"type": "agent_settled", "aborted": False}).encode())

    summary = capture.summary()
    assert summary.saw_event is True
    assert summary.turn_count == 2
    assert summary.final_text == "Implemented feature."
    assert summary.total_cost_usd == 0.03
    assert summary.last_stop_reason == "stop"
    assert summary.settled_aborted is False
    assert summary.retry_failed is False
    assert summary.error_message == ""


def test_parse_pi_output_variants_and_exit0_quirk() -> None:
    ok_base = ExitInfo(exit_status=0, signal=None, seconds=1.5)
    err_base = ExitInfo(exit_status=1, signal=None, seconds=0.8)

    # Multi-turn success with multiple text parts and summed cost (no double-count).
    m1 = {
        "role": "assistant",
        "content": [{"type": "text", "text": "Step 1"}],
        "usage": {"cost": {"total": 0.015}},
        "stopReason": "toolUse",
    }
    m2 = {
        "role": "assistant",
        "content": [{"type": "text", "text": "All gates passed."}],
        "usage": {"cost": {"total": 0.025}},
        "stopReason": "stop",
    }
    ok = parse_pi_output(
        "\n".join(
            [
                json.dumps({"type": "session", "version": 3, "id": "s1"}),
                json.dumps({"type": "turn_start"}),
                json.dumps({"type": "message_end", "message": m1}),
                json.dumps({"type": "turn_end", "message": m1}),
                json.dumps({"type": "turn_start"}),
                json.dumps({"type": "message_end", "message": m2}),
                json.dumps({"type": "turn_end", "message": m2}),
                json.dumps({"type": "agent_settled", "aborted": False}),
            ]
        ).encode(),
        ok_base,
    )
    assert (ok.reported_state, ok.reported_note, ok.cost_usd) == (
        "done",
        "Step 1\n\nAll gates passed.",
        0.04,
    )

    # Zero cost (local LLM) is preserved; empty text uses fallback.
    zero = parse_pi_output(
        "\n".join(
            [
                json.dumps({"type": "turn_start"}),
                json.dumps(
                    {
                        "type": "message_end",
                        "message": {
                            "role": "assistant",
                            "content": [],
                            "usage": {"cost": {"total": 0}},
                            "stopReason": "stop",
                        },
                    }
                ),
            ]
        ).encode(),
        ok_base,
    )
    assert (zero.reported_state, zero.reported_note, zero.cost_usd) == (
        "done",
        "Completed by pi.",
        0.0,
    )

    # Invalid costs (negative, bool, huge) are ignored -> None.
    bad_cost = parse_pi_output(
        "\n".join(
            [
                json.dumps(
                    {
                        "type": "message_end",
                        "message": {
                            "role": "assistant",
                            "content": [],
                            "usage": {"cost": {"total": -5}},
                            "stopReason": "stop",
                        },
                    }
                ),
                json.dumps(
                    {
                        "type": "message_end",
                        "message": {
                            "role": "assistant",
                            "content": [],
                            "usage": {"cost": {"total": True}},
                            "stopReason": "stop",
                        },
                    }
                ),
                json.dumps(
                    {
                        "type": "message_end",
                        "message": {
                            "role": "assistant",
                            "content": [],
                            "usage": {"cost": {"total": 200_000}},
                            "stopReason": "stop",
                        },
                    }
                ),
            ]
        ).encode(),
        ok_base,
    )
    assert bad_cost.reported_state == "done"
    assert bad_cost.cost_usd is None

    # CRITICAL exit-0 quirk: stopReason in ("error", "aborted", "length") fails!
    err_stop = parse_pi_output(
        "\n".join(
            [
                json.dumps(
                    {
                        "type": "message_end",
                        "message": {
                            "role": "assistant",
                            "content": [],
                            "usage": {"cost": {"total": 0.05}},
                            "stopReason": "error",
                            "errorMessage": "Invalid API key",
                        },
                    }
                ),
                json.dumps({"type": "agent_settled", "aborted": False}),
            ]
        ).encode(),
        ok_base,
    )
    assert (err_stop.reported_state, err_stop.reported_note, err_stop.cost_usd) == (
        "failed",
        "Invalid API key",
        0.05,
    )

    for reason in ("error", "aborted", "length"):
        res = parse_pi_output(
            json.dumps(
                {
                    "type": "message_end",
                    "message": {
                        "role": "assistant",
                        "content": [],
                        "usage": {"cost": {"total": 0.01}},
                        "stopReason": reason,
                    },
                }
            ).encode(),
            ok_base,
        )
        assert res.reported_state == "failed"
        assert res.reported_note == f"Pi failed (stopReason {reason})."
        assert res.cost_usd == 0.01

    # CRITICAL exit-0 quirk: agent_settled.aborted == True fails even after stop.
    aborted = parse_pi_output(
        "\n".join(
            [
                json.dumps(
                    {
                        "type": "message_end",
                        "message": {
                            "role": "assistant",
                            "content": [],
                            "usage": {"cost": {"total": 0.02}},
                            "stopReason": "stop",
                        },
                    }
                ),
                json.dumps({"type": "agent_settled", "aborted": True}),
            ]
        ).encode(),
        ok_base,
    )
    assert (aborted.reported_state, aborted.reported_note, aborted.cost_usd) == (
        "failed",
        "Pi run was aborted.",
        0.02,
    )

    # CRITICAL exit-0 quirk: auto_retry_end.success == False fails with finalError.
    retry_fail = parse_pi_output(
        "\n".join(
            [
                json.dumps({"type": "turn_start"}),
                json.dumps({"type": "auto_retry_start", "attempt": 1}),
                json.dumps(
                    {
                        "type": "auto_retry_end",
                        "success": False,
                        "attempt": 3,
                        "finalError": "429 Too Many Requests",
                    }
                ),
                json.dumps({"type": "agent_settled", "aborted": False}),
            ]
        ).encode(),
        ok_base,
    )
    assert (retry_fail.reported_state, retry_fail.reported_note) == (
        "failed",
        "429 Too Many Requests",
    )

    # Transient error that recovered via retry succeeds on final stopReason="stop".
    recovered = parse_pi_output(
        "\n".join(
            [
                json.dumps({"type": "turn_start"}),
                json.dumps(
                    {
                        "type": "message_end",
                        "message": {
                            "role": "assistant",
                            "content": [],
                            "usage": {"cost": {"total": 0.01}},
                            "stopReason": "error",
                            "errorMessage": "503 Overloaded",
                        },
                    }
                ),
                json.dumps({"type": "auto_retry_start", "attempt": 1}),
                json.dumps({"type": "auto_retry_end", "success": True, "attempt": 1}),
                json.dumps(
                    {
                        "type": "message_end",
                        "message": {
                            "role": "assistant",
                            "content": [{"type": "text", "text": "Recovered cleanly."}],
                            "usage": {"cost": {"total": 0.02}},
                            "stopReason": "stop",
                        },
                    }
                ),
                json.dumps({"type": "agent_settled", "aborted": False}),
            ]
        ).encode(),
        ok_base,
    )
    assert (recovered.reported_state, recovered.reported_note, recovered.cost_usd) == (
        "done",
        "Recovered cleanly.",
        0.03,
    )

    # Non-zero exit with events but no error falls back to exit status.
    nz = parse_pi_output(
        json.dumps({"type": "session", "version": 3, "id": "s1"}).encode(),
        err_base,
    )
    assert nz.reported_state == "failed"
    assert nz.reported_note == "Pi failed (exit status 1)."

    # Empty stdout, malformed JSON, unrelated JSON, and signals leave info unchanged.
    assert parse_pi_output(b"", err_base) == err_base
    assert parse_pi_output(b"not json at all\n", err_base) == err_base
    assert parse_pi_output(b'{"hello": "world"}', err_base) == err_base
    sig_info = ExitInfo(exit_status=None, signal="SIGTERM", seconds=1.0)
    assert (
        parse_pi_output(
            json.dumps(
                {
                    "type": "message_end",
                    "message": {
                        "role": "assistant",
                        "content": [{"type": "text", "text": "ok"}],
                        "stopReason": "stop",
                    },
                }
            ).encode(),
            sig_info,
        )
        == sig_info
    )


def test_parse_pi_output_redacts_tokens_and_bounds_text_flood() -> None:
    token = make_token()
    raw_text = f"\x00\x07\x1bstart\t\n{token} " + ("x" * 4500)
    parsed = parse_pi_output(
        json.dumps(
            {
                "type": "message_end",
                "message": {
                    "role": "assistant",
                    "content": [{"type": "text", "text": raw_text}],
                    "stopReason": "stop",
                },
            }
        ).encode(),
        ExitInfo(exit_status=0, signal=None, seconds=1.0),
    )
    assert parsed.reported_state == "done"
    assert parsed.reported_note is not None
    assert len(parsed.reported_note) <= 4000
    assert token not in parsed.reported_note
    assert "kaban_[hidden]" in parsed.reported_note
    assert "\x00" not in parsed.reported_note
    assert "\x07" not in parsed.reported_note
    assert "\x1b" not in parsed.reported_note
    assert "\t\n" in parsed.reported_note

    # Many text segments keep the final summary within the 4000-char cap.
    capture = _PiCapture()
    for i in range(100):
        capture.feed(
            json.dumps(
                {
                    "type": "message_end",
                    "message": {
                        "role": "assistant",
                        "content": [
                            {"type": "text", "text": f"seg-{i} " + ("y" * 200)}
                        ],
                        "stopReason": "toolUse",
                    },
                }
            ).encode()
        )
    capture.feed(
        json.dumps(
            {
                "type": "message_end",
                "message": {
                    "role": "assistant",
                    "content": [{"type": "text", "text": "FINAL SUMMARY"}],
                    "stopReason": "stop",
                },
            }
        ).encode()
    )
    summary = capture.summary()
    assert len(summary.final_text) <= 4000
    assert summary.final_text.endswith("FINAL SUMMARY")


# -- router & check & spawn-failure worktree abort ----------------------------


def test_pi_router_check_binary_git_and_repos(tmp_path: Path) -> None:
    (tmp_path / "skills").mkdir()
    not_a_repo = tmp_path / "plain"
    not_a_repo.mkdir()
    cfg = tmp_path / "dispatcher.toml"
    cfg.write_text(
        toml_text(
            {
                "actor": "dispatcher",
                "profiles": {
                    "pi": {
                        "adapter": "pi",
                        "command": ["no-such-pi-binary"],
                        "reporter": "agent:pi",
                        "repos": {"org/plain": str(not_a_repo)},
                        "worktree": True,
                    }
                },
            }
        )
    )
    settings, _ = load_config(cfg)
    router = AdapterRouter(
        Log(io.StringIO()), settings.config_dir, {"PATH": str(tmp_path)}
    )
    keys = [error.key for error in router.check(settings.profiles["pi"])]
    assert "profiles.pi.command[0]" in keys
    assert "profiles.pi.worktree" in keys
    assert "profiles.pi.repos.org/plain" in keys


def test_pi_spawn_failure_aborts_worktree_and_branch(tmp_path: Path) -> None:
    repo = init_repo(tmp_path / "repo")
    (tmp_path / "skills").mkdir()
    missing_bin = tmp_path / "vanished-pi"
    cfg = tmp_path / "dispatcher.toml"
    cfg.write_text(
        toml_text(
            {
                "actor": "dispatcher",
                "profiles": {
                    "pi": {
                        "adapter": "pi",
                        "command": [str(missing_bin)],
                        "reporter": "agent:pi",
                        "repos": {"org/repo": str(repo)},
                        "worktree": True,
                    }
                },
            }
        )
    )
    settings, _ = load_config(cfg)
    (tmp_path / "state").mkdir()
    run_dir = (
        tmp_path / "state" / "runs" / "build" / "task-0001" / "r1-20261130T000000Z"
    )
    create_run_dir(tmp_path / "state", run_dir, {"id": "r1"}, {"id": "task-0001"}, b"")
    ctx = context(
        run_dir,
        profile=settings.profiles["pi"],
        card_json={"id": "task-0001", "repo": "org/repo", "ai_budget_usd": None},
        state_dir=tmp_path / "state",
    )
    adapter = PiAdapter(Log(io.StringIO()), settings.config_dir, dict(os.environ))
    with pytest.raises(StartFailed):
        asyncio.run(adapter.start(ctx))
    assert not (tmp_path / "state" / "worktrees" / "build-task-0001-r1").exists()
    assert git(repo, "branch", "--list", "kaban/*") == ""


def test_pi_stream_ndjson_survives_truncation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import kaban_dispatcher.adapters.pi as pi_mod

    monkeypatch.setattr(pi_mod, "_MIN_STDOUT_CAPTURE", 512)
    monkeypatch.setattr(pi_mod, "_MAX_STDOUT_CAPTURE", 1024)

    (tmp_path / "skills").mkdir()
    fake = write_fake_pi(tmp_path)
    cfg = tmp_path / "dispatcher.toml"
    cfg.write_text(
        toml_text(
            {
                "actor": "dispatcher",
                "profiles": {
                    "pi": {
                        "adapter": "pi",
                        "command": [str(fake)],
                        "reporter": "agent:pi",
                        "worktree": False,
                        "output_limit": 1024,
                        "env": {
                            "FAKE_PI_FLOOD_LINES": "30",
                            "FAKE_PI_RESPONSE": "Result after heavy streaming.",
                        },
                    }
                },
            }
        )
    )
    settings, _ = load_config(cfg)
    (tmp_path / "state").mkdir()
    run_dir = (
        tmp_path / "state" / "runs" / "build" / "task-0001" / "r1-20261130T000000Z"
    )
    create_run_dir(tmp_path / "state", run_dir, {"id": "r1"}, {"id": "task-0001"}, b"")
    ctx = context(
        run_dir,
        profile=settings.profiles["pi"],
        card_json={"id": "task-0001"},
        state_dir=tmp_path / "state",
    )
    stream = io.StringIO()
    adapter = PiAdapter(Log(stream), settings.config_dir, dict(os.environ))

    async def main() -> tuple[ExitInfo, int]:
        handle = await adapter.start(ctx)
        info = await handle.wait()
        steps = handle.activity.step_count if handle.activity is not None else 0
        return info, steps

    info, steps = asyncio.run(main())
    assert info.exit_status == 0
    assert info.reported_state == "done"
    assert info.reported_note == "Result after heavy streaming."
    # 30 * 0.001 + 0.005 = 0.035 accumulated across truncated file!
    assert info.cost_usd == 0.035
    assert steps == 31
    assert '"output.truncated"' in stream.getvalue()
    assert "Result after heavy streaming." not in (
        run_dir / "pi-result.jsonl"
    ).read_text(errors="replace")


# -- full dispatcher integration with FakeKaban -------------------------------


def pi_board(kaban: FakeKaban) -> None:
    kaban.create_board("build", workflow_w(lane_work={"runner": "pi-dev"}))


def test_pi_dispatch_success_stderr_cost_and_worktree_cleanup(
    kaban: FakeKaban, folder: Folder
) -> None:
    pi_board(kaban)
    repo = init_repo(folder.path / "repos" / "demo")
    fake = write_fake_pi(folder.path)
    records = folder.path / "pi-calls"
    records.mkdir()
    folder.config(
        profiles={
            "pi-dev": {
                "adapter": "pi",
                "command": [str(fake)],
                "reporter": "agent:pi-dev",
                "provider": "anthropic",
                "model": "claude-sonnet-4-6",
                "effort": "medium",
                "allowed_tools": ["read", "edit", "bash"],
                "offline": True,
                "approve": True,
                "repos_dir": str(folder.path / "repos"),
                "worktree": True,
                "cleanup_worktree": "on-done",
                "env": {
                    "FAKE_PI_RECORD": str(records),
                    "FAKE_PI_STDERR": "WARN: noisy stderr warning",
                    "FAKE_PI_COMMIT": "pi-feature.txt",
                },
            }
        }
    )
    program = folder.run()
    program.wait_line("sweep.finished", timeout=5)
    card = kaban.card_in(
        "build", "work", title="Build with pi", repo="org/demo", change="pi-feat"
    )
    wait_for(lambda: kaban.card_lane("build", card) == "review", timeout=8)
    run = kaban.runs("build", card)[0]
    assert run["state"] == "done"
    assert run["note"].startswith("Implemented changes cleanly.\n\nBranch: ")
    assert f"kaban/build/{card}/pi-feat-r1 (1 commit)" in run["note"]
    assert "pi-feature.txt" in run["note"]
    assert len(run["note"]) <= 4000
    assert run["cost_usd"] == 0.042

    # Stderr did not corrupt pi-result.jsonl, while output.log captured both.
    call = json.loads(next(records.glob("call-*.json")).read_text())
    assert call["home"] == os.environ.get("HOME")
    assert call["argv"][call["argv"].index("--mode") + 1] == "json"
    assert "--no-session" in call["argv"]
    assert call["argv"][call["argv"].index("--provider") + 1] == "anthropic"
    assert call["argv"][call["argv"].index("--model") + 1] == "claude-sonnet-4-6"
    assert call["argv"][call["argv"].index("--thinking") + 1] == "medium"
    assert call["argv"][call["argv"].index("--tools") + 1] == "read,edit,bash"
    assert "--offline" in call["argv"]
    assert "--approve" in call["argv"]
    assert call["argv"][-2] == "--"
    assert not call["argv"][-1].startswith("@")

    run_dir = Path(call["env"]["KABAN_RUN_DIR"])
    wt_meta = json.loads((run_dir / "worktree.json").read_text())
    assert Path(call["cwd"]).resolve() == Path(wt_meta["worktree"]).resolve()

    result_file = run_dir / "pi-result.jsonl"
    assert stat.S_IMODE(result_file.stat().st_mode) == 0o600
    events = [json.loads(line) for line in result_file.read_text().splitlines()]
    assert [ev["type"] for ev in events] == [
        "session",
        "agent_start",
        "turn_start",
        "tool_execution_start",
        "tool_execution_end",
        "message_end",
        "turn_end",
        "turn_start",
        "message_end",
        "turn_end",
        "agent_settled",
    ]
    output_log = (run_dir / "output.log").read_text()
    assert "WARN: noisy stderr warning" in output_log
    assert '"type": "tool_execution_start"' in output_log
    assert '"type": "agent_settled"' in output_log

    # Clean worktree directory was removed under on-done, branch + commit kept.
    assert not Path(wt_meta["worktree"]).exists()
    assert git(repo, "branch", "--list", wt_meta["branch"]) != ""
    assert git(repo, "show", f"{wt_meta['branch']}:pi-feature.txt") == f"by {card}"


def test_pi_dispatch_exit0_error_retains_worktree_and_reports_cost(
    kaban: FakeKaban, folder: Folder
) -> None:
    pi_board(kaban)
    init_repo(folder.path / "repos" / "demo")
    fake = write_fake_pi(folder.path)
    folder.config(
        profiles={
            "pi-dev": {
                "adapter": "pi",
                "command": [str(fake)],
                "reporter": "agent:pi-dev",
                "repos_dir": str(folder.path / "repos"),
                "worktree": True,
                "cleanup_worktree": "on-done",
                "env": {"FAKE_PI_MODE": "exit0-error"},
            }
        }
    )
    program = folder.run()
    program.wait_line("sweep.finished", timeout=5)
    card = kaban.card_in("build", "work", repo="demo")
    wait_for(lambda: kaban.card_lane("build", card) == "broken", timeout=8)
    run = kaban.runs("build", card)[0]
    assert run["state"] == "failed"
    assert "Provider rate limit reached" in run["note"]
    assert run["cost_usd"] == 0.017
    assert (folder.path / "state" / "worktrees" / f"build-{card}-r1").is_dir()


def test_pi_dispatch_exit0_aborted_reports_failed(
    kaban: FakeKaban, folder: Folder
) -> None:
    pi_board(kaban)
    fake = write_fake_pi(folder.path)
    folder.config(
        profiles={
            "pi-dev": {
                "adapter": "pi",
                "command": [str(fake)],
                "reporter": "agent:pi-dev",
                "worktree": False,
                "env": {"FAKE_PI_MODE": "exit0-aborted"},
            }
        }
    )
    program = folder.run()
    program.wait_line("sweep.finished", timeout=5)
    card = kaban.card_in("build", "work")
    wait_for(lambda: kaban.card_lane("build", card) == "broken", timeout=8)
    run = kaban.runs("build", card)[0]
    assert run["state"] == "failed"
    assert run["note"] == "Stopped early"
    assert run["cost_usd"] == 0.008


def test_pi_startup_crash_falls_back_to_exit_cause(
    kaban: FakeKaban, folder: Folder
) -> None:
    pi_board(kaban)
    fake = write_fake_pi(folder.path)
    folder.config(
        profiles={
            "pi-dev": {
                "adapter": "pi",
                "command": [str(fake)],
                "reporter": "agent:pi-dev",
                "worktree": False,
                "env": {"FAKE_PI_MODE": "startup-crash"},
            }
        }
    )
    program = folder.run()
    program.wait_line("sweep.finished", timeout=5)
    card = kaban.card_in("build", "work")
    wait_for(lambda: kaban.card_lane("build", card) == "broken", timeout=8)
    run = kaban.runs("build", card)[0]
    assert run["state"] == "failed"
    assert run["note"].startswith("kaban-dispatcher: ")
    assert "exit status 2" in run["note"]


def test_pi_agent_self_report_takes_precedence(
    kaban: FakeKaban, folder: Folder
) -> None:
    pi_board(kaban)
    fake = write_fake_pi(folder.path)
    folder.config(
        profiles={
            "pi-dev": {
                "adapter": "pi",
                "command": [str(fake)],
                "reporter": "agent:pi-dev",
                "worktree": False,
                "env": {"FAKE_PI_MODE": "self-needs-input"},
            }
        }
    )
    program = folder.run()
    program.wait_line("sweep.finished", timeout=5)
    card = kaban.card_in("build", "work")
    wait_for(lambda: kaban.card_lane("build", card) == "asked", timeout=8)
    run = kaban.runs("build", card)[0]
    assert run["state"] == "needs-input"
    assert run["ended_by"] == "agent:pi-dev"
    assert run["question"] == "Which model should run locally?"
    assert run["note"] == "Need local model confirmation."


def test_pi_sanitizes_control_chars_and_long_notes_end_to_end(
    kaban: FakeKaban, folder: Folder
) -> None:
    pi_board(kaban)
    fake = write_fake_pi(folder.path)
    folder.config(
        profiles={
            "pi-dev": {
                "adapter": "pi",
                "command": [str(fake)],
                "reporter": "agent:pi-dev",
                "worktree": False,
                "env": {"FAKE_PI_MODE": "bad-chars"},
            }
        }
    )
    program = folder.run()
    program.wait_line("sweep.finished", timeout=5)
    card = kaban.card_in("build", "work")
    wait_for(lambda: kaban.card_lane("build", card) == "review", timeout=8)
    run = kaban.runs("build", card)[0]
    assert run["state"] == "done"
    assert len(run["note"]) <= 4000
    assert "\x00" not in run["note"] and "\x07" not in run["note"]
    assert "\tpart1\npart2" in run["note"]
    assert run["cost_usd"] == 0.019


def test_pi_parallel_worktrees_on_same_repo(kaban: FakeKaban, folder: Folder) -> None:
    pi_board(kaban)
    repo = init_repo(folder.path / "repos" / "shared")
    fake = write_fake_pi(folder.path)
    folder.config(
        profiles={
            "pi-dev": {
                "adapter": "pi",
                "command": [str(fake)],
                "reporter": "agent:pi-dev",
                "repos_dir": str(folder.path / "repos"),
                "worktree": True,
                "max_parallel": 2,
                "cleanup_worktree": "on-done",
                "env": {"FAKE_PI_COMMIT": "parallel.txt"},
            }
        }
    )
    program = folder.run()
    program.wait_line("sweep.finished", timeout=5)
    c1 = kaban.card_in("build", "work", title="One", repo="shared")
    c2 = kaban.card_in("build", "work", title="Two", repo="shared")
    wait_for(
        lambda: (
            kaban.card_lane("build", c1) == "review"
            and kaban.card_lane("build", c2) == "review"
        ),
        timeout=10,
    )
    branches = git(repo, "branch", "--list", "kaban/build/*").splitlines()
    assert len(branches) == 2


def test_pi_worktree_summary_with_long_response_stays_within_cap(
    kaban: FakeKaban, folder: Folder
) -> None:
    pi_board(kaban)
    init_repo(folder.path / "repos" / "demo")
    fake = write_fake_pi(folder.path)
    folder.config(
        profiles={
            "pi-dev": {
                "adapter": "pi",
                "command": [str(fake)],
                "reporter": "agent:pi-dev",
                "repos_dir": str(folder.path / "repos"),
                "worktree": True,
                "cleanup_worktree": "on-done",
                "env": {
                    "FAKE_PI_COMMIT": "pi-big.txt",
                    "FAKE_PI_RESPONSE_LEN": "5000",
                },
            }
        }
    )
    program = folder.run()
    program.wait_line("sweep.finished", timeout=5)
    card = kaban.card_in("build", "work", repo="demo")
    wait_for(lambda: kaban.card_lane("build", card) == "review", timeout=8)
    run = kaban.runs("build", card)[0]
    assert run["state"] == "done"
    assert len(run["note"]) <= 4000
    assert f"Branch: kaban/build/{card}/r1 (1 commit)" in run["note"]
    assert "pi-big.txt" in run["note"]
