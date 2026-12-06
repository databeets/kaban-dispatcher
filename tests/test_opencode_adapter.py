"""Headless OpenCode v2 adapter: config, NDJSON streaming, cost, PWD & worktrees."""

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
from kaban_dispatcher.adapters.opencode import (
    OpenCodeAdapter,
    _OpenCodeCapture,
    build_argv,
    parse_opencode_output,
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

FAKE_OPENCODE_SCRIPT = """\
import json
import os
import subprocess
import sys
import urllib.request
from pathlib import Path

# Mirror real OpenCode v2 behavior: process.env.PWD ?? process.cwd() -> chdir.
pwd_env = os.environ.get("PWD")
if pwd_env:
    os.chdir(pwd_env)

mode = os.environ.get("FAKE_OC_MODE", "success")
session_id = "ses_test_001"


def emit(obj):
    print(json.dumps(obj), flush=True)


def emit_step_start(ts):
    emit({
        "type": "step_start",
        "timestamp": ts,
        "sessionID": session_id,
        "part": {"type": "step-start"},
    })


def emit_tool(ts, tool, title):
    emit({
        "type": "tool_use",
        "timestamp": ts,
        "sessionID": session_id,
        "part": {
            "type": "tool",
            "tool": tool,
            "state": {"status": "completed", "title": title},
        },
    })


def emit_text(ts, text):
    emit({
        "type": "text",
        "timestamp": ts,
        "sessionID": session_id,
        "part": {"type": "text", "text": text},
    })


def emit_step_finish(ts, reason, cost):
    emit({
        "type": "step_finish",
        "timestamp": ts,
        "sessionID": session_id,
        "part": {"type": "step-finish", "reason": reason, "cost": cost},
    })


record_dir = os.environ.get("FAKE_OC_RECORD")
if record_dir:
    card_tag = os.environ.get("KABAN_CARD", "x")
    rec_path = Path(record_dir) / f"call-{card_tag}-{os.getpid()}.json"
    rec_path.write_text(json.dumps({
        "argv": sys.argv[1:],
        "cwd": os.getcwd(),
        "pwd": os.environ.get("PWD"),
        "home": os.environ.get("HOME"),
        "env": {k: v for k, v in os.environ.items() if k.startswith("KABAN_")},
    }))

if os.environ.get("FAKE_OC_STDERR"):
    sys.stderr.write(os.environ["FAKE_OC_STDERR"] + "\\n")
    sys.stderr.flush()

if os.environ.get("FAKE_OC_COMMIT"):
    fname = os.environ["FAKE_OC_COMMIT"]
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
        "question": "Which provider should be configured?",
        "note": "Need provider confirmation.",
    }).encode()
    headers = {"Content-Type": "application/json"}
    if os.environ.get("KABAN_TOKEN"):
        headers["Authorization"] = f"Bearer {os.environ['KABAN_TOKEN']}"
    req = urllib.request.Request(url, data=body, headers=headers, method="POST")
    with urllib.request.urlopen(req, timeout=5) as resp:
        resp.read()
    emit_step_start(1)
    emit_text(2, "Asked user.")
    emit_step_finish(3, "stop", 0.015)
    sys.exit(0)

if mode == "error":
    emit_step_start(1)
    emit_step_finish(2, "tool-calls", 0.012)
    emit({
        "type": "error",
        "timestamp": 3,
        "sessionID": session_id,
        "error": {"type": "APIError", "message": "Provider rate limit reached"},
    })
    sys.exit(1)

if mode == "startup-crash":
    sys.stderr.write("fatal: failed to start opencode runtime\\n")
    sys.stderr.flush()
    sys.exit(2)

if mode == "bad-chars":
    raw_resp = "done\\x00\\x07\\x1b[32m\\tpart1\\npart2 " + ("z" * 4500)
    emit_step_start(1)
    emit_text(2, raw_resp)
    emit_step_finish(3, "stop", 0.019)
    sys.exit(0)

flood = int(os.environ.get("FAKE_OC_FLOOD_LINES", "0"))
if flood > 0:
    pad = "x" * 120
    for i in range(flood):
        emit_step_start(i * 3 + 1)
        emit_tool(i * 3 + 2, "read", pad)
        emit_step_finish(i * 3 + 3, "tool-calls", 0.001)
    response_text = os.environ.get("FAKE_OC_RESPONSE", "Result after heavy streaming.")
    emit_step_start(900)
    emit_text(901, response_text)
    emit_step_finish(902, "stop", 0.005)
    sys.exit(0)

response_text = os.environ.get("FAKE_OC_RESPONSE", "Implemented changes cleanly.")
if os.environ.get("FAKE_OC_RESPONSE_LEN"):
    response_text = "A" * int(os.environ["FAKE_OC_RESPONSE_LEN"])

emit_step_start(1)
emit_tool(2, "edit", "Edit file")
emit_step_finish(3, "tool-calls", 0.015)
emit_step_start(4)
emit_text(5, response_text)
emit_step_finish(6, "stop", 0.027)
sys.exit(0)
"""


def write_fake_opencode(folder: Path, name: str = "fake-opencode") -> Path:
    path = folder / name
    path.write_text(f"#!{sys.executable}\n{FAKE_OPENCODE_SCRIPT}")
    path.chmod(0o755)
    return path


# -- config validation & serialization ----------------------------------------


def test_opencode_config_defaults_and_settings_json(tmp_path: Path) -> None:
    (tmp_path / "skills").mkdir()
    repos_dir = tmp_path / "repos"
    repo = init_repo(repos_dir / "demo")
    cfg = tmp_path / "dispatcher.toml"
    cfg.write_text(
        'actor = "dispatcher"\n'
        "[profiles.oc]\n"
        'adapter = "opencode"\n'
        'reporter = "agent:oc"\n'
        'model = "anthropic/claude-sonnet-4-6"\n'
        'effort = "high"\n'
        'agent = "build"\n'
        "skip_permissions = true\n"
        'server_url = "http://127.0.0.1:4096"\n'
        'repos_dir = "repos"\n'
        "worktree = true\n"
        'base_branch = "main"\n'
        'cleanup_worktree = "on-done"\n'
        "[profiles.oc.repos]\n"
        '"org/demo" = "repos/demo"\n'
        "[profiles.cmd]\n"
        f'command = ["{sys.executable}"]\n'
        'reporter = "agent:cmd"\n'
    )
    settings, _ = load_config(cfg)
    p = settings.profiles["oc"]
    assert p.adapter == "opencode"
    assert p.command == ("opencode",)
    assert p.model == "anthropic/claude-sonnet-4-6"
    assert p.effort == "high"
    assert p.agent == "build"
    assert p.skip_permissions is True
    assert p.server_url == "http://127.0.0.1:4096"
    assert p.repos_dir == repos_dir
    assert p.repos == {"org/demo": repo}
    assert p.worktree is True
    assert p.base_branch == "main"
    assert p.cleanup_worktree == "on-done"

    serialized = settings_json(settings)["profiles"]["oc"]
    assert serialized["adapter"] == "opencode"
    assert serialized["command"] == ["opencode"]
    assert serialized["agent"] == "build"
    assert serialized["skip_permissions"] is True
    assert serialized["server_url"] == "http://127.0.0.1:4096"
    assert serialized["repos"] == {"org/demo": str(repo)}
    for excluded in (
        "permission_mode",
        "allowed_tools",
        "max_budget_usd",
        "mode",
        "sandbox",
    ):
        assert excluded not in serialized

    # Command profile serialization remains exact (no adapter-specific keys).
    cmd_serialized = settings_json(settings)["profiles"]["cmd"]
    assert "adapter" not in cmd_serialized
    assert "agent" not in cmd_serialized
    assert "server_url" not in cmd_serialized
    assert "skip_permissions" not in cmd_serialized

    # Every serialized key is also documented in README.md.
    readme = (Path(__file__).parent.parent / "README.md").read_text()
    for key in serialized:
        assert f"{key} = " in readme or f"`{key}`" in readme, key


def test_opencode_minimal_defaults(tmp_path: Path) -> None:
    (tmp_path / "skills").mkdir()
    cfg = tmp_path / "dispatcher.toml"
    cfg.write_text(
        'actor = "dispatcher"\n'
        "[profiles.oc]\n"
        'adapter = "opencode"\n'
        'reporter = "agent:oc"\n'
    )
    settings, _ = load_config(cfg)
    p = settings.profiles["oc"]
    assert p.command == ("opencode",)
    assert p.model is None
    assert p.effort is None
    assert p.agent is None
    assert p.skip_permissions is False
    assert p.server_url is None
    assert p.worktree is True
    assert p.cleanup_worktree == "on-done"


@pytest.mark.parametrize(
    ("overrides", "expected_key"),
    [
        # Cross-adapter rejections: Claude-only keys on opencode.
        (
            {"adapter": "opencode", "permission_mode": "auto"},
            "profiles.p.permission_mode",
        ),
        (
            {"adapter": "opencode", "allowed_tools": ["Read"]},
            "profiles.p.allowed_tools",
        ),
        (
            {"adapter": "opencode", "max_budget_usd": 5.0},
            "profiles.p.max_budget_usd",
        ),
        # Cross-adapter rejections: Antigravity-only keys on opencode.
        ({"adapter": "opencode", "mode": "auto"}, "profiles.p.mode"),
        ({"adapter": "opencode", "sandbox": True}, "profiles.p.sandbox"),
        # Cross-adapter rejections: OpenCode-only keys on command, claude, antigravity.
        ({"adapter": "command", "agent": "build"}, "profiles.p.agent"),
        (
            {"adapter": "command", "server_url": "http://127.0.0.1:4096"},
            "profiles.p.server_url",
        ),
        ({"adapter": "claude", "agent": "build"}, "profiles.p.agent"),
        (
            {"adapter": "claude", "server_url": "http://127.0.0.1:4096"},
            "profiles.p.server_url",
        ),
        ({"adapter": "antigravity", "agent": "build"}, "profiles.p.agent"),
        (
            {"adapter": "antigravity", "server_url": "http://127.0.0.1:4096"},
            "profiles.p.server_url",
        ),
        # Invalid opencode key values.
        ({"adapter": "opencode", "agent": ""}, "profiles.p.agent"),
        ({"adapter": "opencode", "agent": "  build"}, "profiles.p.agent"),
        ({"adapter": "opencode", "agent": "build\nplan"}, "profiles.p.agent"),
        ({"adapter": "opencode", "agent": "-build"}, "profiles.p.agent"),
        ({"adapter": "opencode", "agent": 123}, "profiles.p.agent"),
        ({"adapter": "opencode", "skip_permissions": 1}, "profiles.p.skip_permissions"),
        (
            {"adapter": "opencode", "server_url": "ftp://127.0.0.1:4096"},
            "profiles.p.server_url",
        ),
        (
            {"adapter": "opencode", "server_url": "http://127.0.0.1:4096/api"},
            "profiles.p.server_url",
        ),
        (
            {"adapter": "opencode", "server_url": "http://user@127.0.0.1:4096"},
            "profiles.p.server_url",
        ),
        (
            {"adapter": "opencode", "server_url": "http://127.0.0.1:99999"},
            "profiles.p.server_url",
        ),
        ({"adapter": "opencode", "server_url": 4096}, "profiles.p.server_url"),
        ({"adapter": "opencode", "effort": "turbo"}, "profiles.p.effort"),
        ({"adapter": "opencode", "worktree": "yes"}, "profiles.p.worktree"),
        ({"adapter": "opencode", "base_branch": "-bad"}, "profiles.p.base_branch"),
        (
            {"adapter": "opencode", "cleanup_worktree": "soon"},
            "profiles.p.cleanup_worktree",
        ),
        ({"adapter": "opencode", "repos_dir": "missing"}, "profiles.p.repos_dir"),
        (
            {"adapter": "opencode", "repos": {"a/b": "missing"}},
            "profiles.p.repos.a/b",
        ),
    ],
)
def test_opencode_config_validation_errors(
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


# -- argv & environment -------------------------------------------------------


def test_build_argv_flags_variants_and_folded_prompt(tmp_path: Path) -> None:
    (tmp_path / "skills").mkdir()
    fake = write_fake_opencode(tmp_path)
    cfg = tmp_path / "dispatcher.toml"
    cfg.write_text(
        toml_text(
            {
                "actor": "dispatcher",
                "profiles": {
                    "full": {
                        "adapter": "opencode",
                        "command": [str(fake)],
                        "reporter": "agent:full",
                        "model": "anthropic/claude-sonnet-4-6",
                        "effort": "high",
                        "agent": "build",
                        "skip_permissions": True,
                        "worktree": False,
                    },
                    "prevariant": {
                        "adapter": "opencode",
                        "command": [str(fake)],
                        "reporter": "agent:pv",
                        "model": "openai/gpt-5#xhigh",
                        "effort": "low",
                        "server_url": "http://127.0.0.1:4096",
                        "worktree": False,
                    },
                    "minimal": {
                        "adapter": "opencode",
                        "command": [str(fake)],
                        "reporter": "agent:m",
                        "effort": "high",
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
        card_json={"id": "task-0007", "title": "Add opencode", "repo": "org/demo"},
    )
    argv = build_argv(ctx, settings.config_dir, wt, wt.worktree)
    assert argv[0] == str(fake)
    assert argv[1] == "run"
    assert "--standalone" in argv
    assert "--server" not in argv
    assert "--archived" in argv
    assert argv[argv.index("--format") + 1] == "json"
    assert "--auto" in argv
    assert argv[argv.index("--agent") + 1] == "build"
    assert argv[argv.index("-m") + 1] == "anthropic/claude-sonnet-4-6#high"
    assert argv[argv.index("--title") + 1] == "build/task-0007 (work r1)"
    assert argv[-2] == "--"

    prompt = argv[-1]
    assert "running non-interactively under kaban-dispatcher" in prompt
    assert str(wt.worktree) in prompt
    assert wt.branch in prompt
    assert "Work on Kaban card task-0007 (Add opencode)" in prompt
    assert str(run_dir / "skill.md") in prompt

    # Pre-variant model is not double-suffixed; server_url replaces --standalone.
    ctx_pv = context(run_dir, profile=settings.profiles["prevariant"])
    argv_pv = build_argv(ctx_pv, settings.config_dir, None, tmp_path)
    assert "--standalone" not in argv_pv
    assert argv_pv[argv_pv.index("--server") + 1] == "http://127.0.0.1:4096"
    assert argv_pv[argv_pv.index("-m") + 1] == "openai/gpt-5#xhigh"
    assert "--auto" not in argv_pv
    assert "--agent" not in argv_pv

    # Minimal profile (effort without model) omits optional flags and `-m`.
    ctx_min = context(run_dir, profile=settings.profiles["minimal"])
    argv_min = build_argv(ctx_min, settings.config_dir, None, tmp_path)
    assert "--standalone" in argv_min
    assert "--archived" in argv_min
    for flag in ("--server", "--auto", "--agent", "-m", "--variant"):
        assert flag not in argv_min

    # command_env preserves HOME for OpenCode config/auth under ~/.local/share/opencode.
    env = command_env({"PATH": "/usr/bin", "HOME": "/example/home"}, ctx_min)
    assert env["HOME"] == "/example/home"

    # yolo passes --auto (without duplicating when skip_permissions=True).
    min_prof = settings.profiles["minimal"]
    ctx_yolo = context(run_dir, profile=replace(min_prof, yolo=True))
    argv_yolo = build_argv(ctx_yolo, settings.config_dir, None, tmp_path)
    assert argv_yolo.count("--auto") == 1

    full_prof = settings.profiles["full"]
    ctx_both = context(run_dir, profile=replace(full_prof, yolo=True))
    argv_both = build_argv(ctx_both, settings.config_dir, None, tmp_path)
    assert argv_both.count("--auto") == 1


# -- NDJSON capture, activity tracking & parsing ------------------------------


def test_opencode_capture_steps_tools_retry_and_cost() -> None:
    tracker = ActivityTracker(started_mono=10.0)
    capture = _OpenCodeCapture(activity=tracker)

    capture.feed(b"not json at all")
    capture.feed(json.dumps({"type": "unknown_event", "data": 1}).encode())
    assert not capture.summary().saw_event
    assert tracker.step_count == 0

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
                    "tool": "bash",
                    "state": {"status": "completed", "title": "Run pytest"},
                },
            }
        ).encode()
    )
    assert tracker.step_count == 1
    assert tracker.last_step_summary == "Step 1 · bash"

    capture.feed(
        json.dumps(
            {"type": "retry", "timestamp": 3, "sessionID": "s1", "attempt": 1}
        ).encode()
    )
    assert tracker.step_count == 1
    assert tracker.last_step_summary == "Step 1 · retry"

    capture.feed(
        json.dumps(
            {"type": "background_wait", "timestamp": 4, "sessionID": "s1"}
        ).encode()
    )
    assert tracker.step_count == 1
    assert tracker.last_step_summary == "Step 1 · waiting"

    capture.feed(
        json.dumps(
            {
                "type": "step_finish",
                "timestamp": 5,
                "sessionID": "s1",
                "part": {"type": "step-finish", "reason": "tool-calls", "cost": 0.01},
            }
        ).encode()
    )
    capture.feed(
        json.dumps(
            {
                "type": "step_start",
                "timestamp": 6,
                "sessionID": "s1",
                "part": {"type": "step-start"},
            }
        ).encode()
    )
    assert tracker.step_count == 2
    assert tracker.last_step_summary == "Step 2 · working"

    capture.feed(
        json.dumps(
            {
                "type": "text",
                "timestamp": 7,
                "sessionID": "s1",
                "part": {"type": "text", "text": "Implemented feature."},
            }
        ).encode()
    )
    capture.feed(
        json.dumps(
            {
                "type": "step_finish",
                "timestamp": 8,
                "sessionID": "s1",
                "part": {"type": "step-finish", "reason": "stop", "cost": 0.02},
            }
        ).encode()
    )

    summary = capture.summary()
    assert summary.saw_event is True
    assert summary.step_count == 2
    assert summary.final_text == "Implemented feature."
    assert summary.total_cost_usd == 0.03
    assert summary.last_reason == "stop"
    assert summary.has_error is False


def test_parse_opencode_output_variants() -> None:
    ok_base = ExitInfo(exit_status=0, signal=None, seconds=1.5)
    err_base = ExitInfo(exit_status=1, signal=None, seconds=0.8)

    # Multi-step success with multiple text parts and summed cost.
    ok = parse_opencode_output(
        "\n".join(
            [
                json.dumps({"type": "step_start", "part": {"type": "step-start"}}),
                json.dumps(
                    {"type": "text", "part": {"type": "text", "text": "Step 1"}}
                ),
                json.dumps(
                    {
                        "type": "step_finish",
                        "part": {
                            "type": "step-finish",
                            "reason": "tool-calls",
                            "cost": 0.015,
                        },
                    }
                ),
                json.dumps({"type": "step_start", "part": {"type": "step-start"}}),
                json.dumps(
                    {
                        "type": "text",
                        "part": {"type": "text", "text": "All gates passed."},
                    }
                ),
                json.dumps(
                    {
                        "type": "step_finish",
                        "part": {
                            "type": "step-finish",
                            "reason": "stop",
                            "cost": 0.025,
                        },
                    }
                ),
            ]
        ).encode(),
        ok_base,
    )
    assert (ok.reported_state, ok.reported_note, ok.cost_usd) == (
        "done",
        "Step 1\n\nAll gates passed.",
        0.04,
    )

    # Zero cost is preserved (matches ClaudeAdapter); empty text uses fallback.
    zero = parse_opencode_output(
        "\n".join(
            [
                json.dumps({"type": "step_start", "part": {"type": "step-start"}}),
                json.dumps(
                    {
                        "type": "step_finish",
                        "part": {"type": "step-finish", "reason": "stop", "cost": 0},
                    }
                ),
            ]
        ).encode(),
        ok_base,
    )
    assert (zero.reported_state, zero.reported_note, zero.cost_usd) == (
        "done",
        "Completed by opencode.",
        0.0,
    )

    # Invalid costs (negative, bool, string, NaN/huge) are ignored -> None.
    bad_cost = parse_opencode_output(
        "\n".join(
            [
                json.dumps(
                    {
                        "type": "step_finish",
                        "part": {"type": "step-finish", "reason": "stop", "cost": -5},
                    }
                ),
                json.dumps(
                    {
                        "type": "step_finish",
                        "part": {"type": "step-finish", "reason": "stop", "cost": True},
                    }
                ),
                json.dumps(
                    {
                        "type": "step_finish",
                        "part": {
                            "type": "step-finish",
                            "reason": "stop",
                            "cost": 200_000,
                        },
                    }
                ),
            ]
        ).encode(),
        ok_base,
    )
    assert bad_cost.reported_state == "done"
    assert bad_cost.cost_usd is None

    # Error event fails even on exit 0 and preserves accumulated cost.
    err_ev = parse_opencode_output(
        "\n".join(
            [
                json.dumps(
                    {
                        "type": "step_finish",
                        "part": {
                            "type": "step-finish",
                            "reason": "tool-calls",
                            "cost": 0.05,
                        },
                    }
                ),
                json.dumps(
                    {
                        "type": "error",
                        "error": {"type": "AuthError", "message": "Invalid API key"},
                    }
                ),
            ]
        ).encode(),
        ok_base,
    )
    assert (err_ev.reported_state, err_ev.reported_note, err_ev.cost_usd) == (
        "failed",
        "Invalid API key",
        0.05,
    )

    # Error event with nested data.message and string error variants.
    err_nested = parse_opencode_output(
        json.dumps(
            {
                "type": "error",
                "error": {"name": "APIError", "data": {"message": "Quota hit"}},
            }
        ).encode(),
        err_base,
    )
    assert (err_nested.reported_state, err_nested.reported_note) == (
        "failed",
        "Quota hit",
    )

    err_str = parse_opencode_output(
        json.dumps({"type": "error", "error": "Boom"}).encode(), err_base
    )
    assert (err_str.reported_state, err_str.reported_note) == ("failed", "Boom")

    # step_finish with reason "error" or "content-filter" fails even on exit 0.
    for reason in ("error", "content-filter"):
        res = parse_opencode_output(
            json.dumps(
                {
                    "type": "step_finish",
                    "part": {"type": "step-finish", "reason": reason, "cost": 0.01},
                }
            ).encode(),
            ok_base,
        )
        assert res.reported_state == "failed"
        assert res.reported_note == f"OpenCode failed (reason {reason})."
        assert res.cost_usd == 0.01

    # Non-zero exit with events but no error falls back to exit status.
    nz = parse_opencode_output(
        json.dumps({"type": "step_start", "part": {"type": "step-start"}}).encode(),
        err_base,
    )
    assert nz.reported_state == "failed"
    assert nz.reported_note == "OpenCode failed (exit status 1)."

    # Empty stdout, malformed JSON, unrelated JSON, and signals leave info unchanged.
    assert parse_opencode_output(b"", err_base) == err_base
    assert parse_opencode_output(b"not json at all\n", err_base) == err_base
    assert parse_opencode_output(b'{"hello": "world"}', err_base) == err_base
    sig_info = ExitInfo(exit_status=None, signal="SIGTERM", seconds=1.0)
    assert (
        parse_opencode_output(
            json.dumps(
                {"type": "text", "part": {"type": "text", "text": "ok"}}
            ).encode(),
            sig_info,
        )
        == sig_info
    )


def test_parse_opencode_output_redacts_tokens_and_bounds_text_flood() -> None:
    token = make_token()
    raw_text = f"\x00\x07\x1bstart\t\n{token} " + ("x" * 4500)
    parsed = parse_opencode_output(
        json.dumps(
            {"type": "text", "part": {"type": "text", "text": raw_text}}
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
    capture = _OpenCodeCapture()
    for i in range(100):
        capture.feed(
            json.dumps(
                {
                    "type": "text",
                    "part": {"type": "text", "text": f"seg-{i} " + ("y" * 200)},
                }
            ).encode()
        )
    capture.feed(
        json.dumps(
            {"type": "text", "part": {"type": "text", "text": "FINAL SUMMARY"}}
        ).encode()
    )
    summary = capture.summary()
    assert len(summary.final_text) <= 4000
    assert summary.final_text.endswith("FINAL SUMMARY")


# -- router & check & spawn-failure worktree abort ----------------------------


def test_opencode_router_check_binary_git_and_repos(tmp_path: Path) -> None:
    (tmp_path / "skills").mkdir()
    not_a_repo = tmp_path / "plain"
    not_a_repo.mkdir()
    cfg = tmp_path / "dispatcher.toml"
    cfg.write_text(
        toml_text(
            {
                "actor": "dispatcher",
                "profiles": {
                    "oc": {
                        "adapter": "opencode",
                        "command": ["no-such-opencode-binary"],
                        "reporter": "agent:oc",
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
    keys = [error.key for error in router.check(settings.profiles["oc"])]
    assert "profiles.oc.command[0]" in keys
    assert "profiles.oc.worktree" in keys
    assert "profiles.oc.repos.org/plain" in keys


def test_opencode_spawn_failure_aborts_worktree_and_branch(tmp_path: Path) -> None:
    repo = init_repo(tmp_path / "repo")
    (tmp_path / "skills").mkdir()
    missing_bin = tmp_path / "vanished-opencode"
    cfg = tmp_path / "dispatcher.toml"
    cfg.write_text(
        toml_text(
            {
                "actor": "dispatcher",
                "profiles": {
                    "oc": {
                        "adapter": "opencode",
                        "command": [str(missing_bin)],
                        "reporter": "agent:oc",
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
        tmp_path / "state" / "runs" / "build" / "task-0001" / "r1-20261129T000000Z"
    )
    create_run_dir(tmp_path / "state", run_dir, {"id": "r1"}, {"id": "task-0001"}, b"")
    ctx = context(
        run_dir,
        profile=settings.profiles["oc"],
        card_json={"id": "task-0001", "repo": "org/repo", "ai_budget_usd": None},
        state_dir=tmp_path / "state",
    )
    adapter = OpenCodeAdapter(Log(io.StringIO()), settings.config_dir, dict(os.environ))
    with pytest.raises(StartFailed):
        asyncio.run(adapter.start(ctx))
    assert not (tmp_path / "state" / "worktrees" / "build-task-0001-r1").exists()
    assert git(repo, "branch", "--list", "kaban/*") == ""


def test_opencode_sets_pwd_to_worktree_overriding_inherited_pwd(tmp_path: Path) -> None:
    repo = init_repo(tmp_path / "repo")
    (tmp_path / "skills").mkdir()
    fake = write_fake_opencode(tmp_path)
    records = tmp_path / "records"
    records.mkdir()
    wrong_dir = tmp_path / "wrong-pwd"
    wrong_dir.mkdir()
    cfg = tmp_path / "dispatcher.toml"
    cfg.write_text(
        toml_text(
            {
                "actor": "dispatcher",
                "profiles": {
                    "oc": {
                        "adapter": "opencode",
                        "command": [str(fake)],
                        "reporter": "agent:oc",
                        "repos": {"org/repo": str(repo)},
                        "worktree": True,
                        "inherit_env": ["PWD"],
                        "env": {
                            "PWD": str(wrong_dir),
                            "FAKE_OC_RECORD": str(records),
                        },
                    }
                },
            }
        )
    )
    settings, _ = load_config(cfg)
    (tmp_path / "state").mkdir()
    run_dir = (
        tmp_path / "state" / "runs" / "build" / "task-0007" / "r1-20261129T000000Z"
    )
    create_run_dir(tmp_path / "state", run_dir, {"id": "r1"}, {"id": "task-0007"}, b"")
    ctx = context(
        run_dir,
        profile=settings.profiles["oc"],
        card_json={"id": "task-0007", "repo": "org/repo"},
        state_dir=tmp_path / "state",
    )
    base_env = dict(os.environ)
    base_env["PWD"] = str(wrong_dir)
    adapter = OpenCodeAdapter(Log(io.StringIO()), settings.config_dir, base_env)

    async def main() -> tuple[ExitInfo, Path | None]:
        handle = await adapter.start(ctx)
        wt_path = handle.worktree_path
        info = await handle.wait()
        await handle.cleanup("done")
        return info, wt_path

    info, wt_path = asyncio.run(main())
    assert info.reported_state == "done"
    assert wt_path is not None
    call = json.loads(next(records.glob("call-*.json")).read_text())
    assert Path(call["pwd"]).resolve() == wt_path.resolve()
    assert Path(call["cwd"]).resolve() == wt_path.resolve()


def test_opencode_stream_ndjson_survives_truncation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import kaban_dispatcher.adapters.opencode as oc_mod

    monkeypatch.setattr(oc_mod, "_MIN_STDOUT_CAPTURE", 512)
    monkeypatch.setattr(oc_mod, "_MAX_STDOUT_CAPTURE", 1024)

    (tmp_path / "skills").mkdir()
    fake = write_fake_opencode(tmp_path)
    cfg = tmp_path / "dispatcher.toml"
    cfg.write_text(
        toml_text(
            {
                "actor": "dispatcher",
                "profiles": {
                    "oc": {
                        "adapter": "opencode",
                        "command": [str(fake)],
                        "reporter": "agent:oc",
                        "worktree": False,
                        "output_limit": 1024,
                        "env": {
                            "FAKE_OC_FLOOD_LINES": "30",
                            "FAKE_OC_RESPONSE": "Result after heavy streaming.",
                        },
                    }
                },
            }
        )
    )
    settings, _ = load_config(cfg)
    (tmp_path / "state").mkdir()
    run_dir = (
        tmp_path / "state" / "runs" / "build" / "task-0001" / "r1-20261129T000000Z"
    )
    create_run_dir(tmp_path / "state", run_dir, {"id": "r1"}, {"id": "task-0001"}, b"")
    ctx = context(
        run_dir,
        profile=settings.profiles["oc"],
        card_json={"id": "task-0001"},
        state_dir=tmp_path / "state",
    )
    stream = io.StringIO()
    adapter = OpenCodeAdapter(Log(stream), settings.config_dir, dict(os.environ))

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
        run_dir / "opencode-result.jsonl"
    ).read_text(errors="replace")


# -- full dispatcher integration with FakeKaban -------------------------------


def oc_board(kaban: FakeKaban) -> None:
    kaban.create_board("build", workflow_w(lane_work={"runner": "oc-dev"}))


def test_opencode_dispatch_success_stderr_cost_and_worktree_cleanup(
    kaban: FakeKaban, folder: Folder
) -> None:
    oc_board(kaban)
    repo = init_repo(folder.path / "repos" / "demo")
    fake = write_fake_opencode(folder.path)
    records = folder.path / "oc-calls"
    records.mkdir()
    folder.config(
        profiles={
            "oc-dev": {
                "adapter": "opencode",
                "command": [str(fake)],
                "reporter": "agent:oc-dev",
                "model": "anthropic/claude-sonnet-4-6",
                "effort": "medium",
                "agent": "build",
                "skip_permissions": True,
                "repos_dir": str(folder.path / "repos"),
                "worktree": True,
                "cleanup_worktree": "on-done",
                "env": {
                    "FAKE_OC_RECORD": str(records),
                    "FAKE_OC_STDERR": "WARN: noisy stderr warning",
                    "FAKE_OC_COMMIT": "oc-feature.txt",
                },
            }
        }
    )
    program = folder.run()
    program.wait_line("sweep.finished", timeout=5)
    card = kaban.card_in(
        "build", "work", title="Build with opencode", repo="org/demo", change="oc-feat"
    )
    wait_for(lambda: kaban.card_lane("build", card) == "review", timeout=8)
    run = kaban.runs("build", card)[0]
    assert run["state"] == "done"
    assert run["note"].startswith("Implemented changes cleanly.\n\nBranch: ")
    assert f"kaban/build/{card}/oc-feat-r1 (1 commit)" in run["note"]
    assert "oc-feature.txt" in run["note"]
    assert len(run["note"]) <= 4000
    assert run["cost_usd"] == 0.042

    # Stderr did not corrupt opencode-result.jsonl, while output.log captured both.
    call = json.loads(next(records.glob("call-*.json")).read_text())
    assert call["home"] == os.environ.get("HOME")
    assert call["argv"][0] == "run"
    assert "--standalone" in call["argv"]
    assert "--archived" in call["argv"]
    assert "--auto" in call["argv"]
    assert call["argv"][call["argv"].index("--format") + 1] == "json"
    assert call["argv"][call["argv"].index("--agent") + 1] == "build"
    assert (
        call["argv"][call["argv"].index("-m") + 1]
        == "anthropic/claude-sonnet-4-6#medium"
    )
    run_dir = Path(call["env"]["KABAN_RUN_DIR"])
    wt_meta = json.loads((run_dir / "worktree.json").read_text())
    assert Path(call["pwd"]).resolve() == Path(wt_meta["worktree"]).resolve()
    assert Path(call["cwd"]).resolve() == Path(wt_meta["worktree"]).resolve()

    result_file = run_dir / "opencode-result.jsonl"
    assert stat.S_IMODE(result_file.stat().st_mode) == 0o600
    events = [json.loads(line) for line in result_file.read_text().splitlines()]
    assert [ev["type"] for ev in events] == [
        "step_start",
        "tool_use",
        "step_finish",
        "step_start",
        "text",
        "step_finish",
    ]
    output_log = (run_dir / "output.log").read_text()
    assert "WARN: noisy stderr warning" in output_log
    assert '"type": "tool_use"' in output_log
    assert '"type": "step_finish"' in output_log

    # Clean worktree directory was removed under on-done, branch + commit kept.
    assert not Path(wt_meta["worktree"]).exists()
    assert git(repo, "branch", "--list", wt_meta["branch"]) != ""
    assert git(repo, "show", f"{wt_meta['branch']}:oc-feature.txt") == f"by {card}"


def test_opencode_dispatch_error_retains_worktree_and_reports_cost(
    kaban: FakeKaban, folder: Folder
) -> None:
    oc_board(kaban)
    init_repo(folder.path / "repos" / "demo")
    fake = write_fake_opencode(folder.path)
    folder.config(
        profiles={
            "oc-dev": {
                "adapter": "opencode",
                "command": [str(fake)],
                "reporter": "agent:oc-dev",
                "repos_dir": str(folder.path / "repos"),
                "worktree": True,
                "cleanup_worktree": "on-done",
                "env": {"FAKE_OC_MODE": "error"},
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
    assert run["cost_usd"] == 0.012
    assert (folder.path / "state" / "worktrees" / f"build-{card}-r1").is_dir()


def test_opencode_startup_crash_falls_back_to_exit_cause(
    kaban: FakeKaban, folder: Folder
) -> None:
    oc_board(kaban)
    fake = write_fake_opencode(folder.path)
    folder.config(
        profiles={
            "oc-dev": {
                "adapter": "opencode",
                "command": [str(fake)],
                "reporter": "agent:oc-dev",
                "worktree": False,
                "env": {"FAKE_OC_MODE": "startup-crash"},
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


def test_opencode_agent_self_report_takes_precedence(
    kaban: FakeKaban, folder: Folder
) -> None:
    oc_board(kaban)
    fake = write_fake_opencode(folder.path)
    folder.config(
        profiles={
            "oc-dev": {
                "adapter": "opencode",
                "command": [str(fake)],
                "reporter": "agent:oc-dev",
                "worktree": False,
                "env": {"FAKE_OC_MODE": "self-needs-input"},
            }
        }
    )
    program = folder.run()
    program.wait_line("sweep.finished", timeout=5)
    card = kaban.card_in("build", "work")
    wait_for(lambda: kaban.card_lane("build", card) == "asked", timeout=8)
    run = kaban.runs("build", card)[0]
    assert run["state"] == "needs-input"
    assert run["ended_by"] == "agent:oc-dev"
    assert run["question"] == "Which provider should be configured?"
    assert run["note"] == "Need provider confirmation."


def test_opencode_sanitizes_control_chars_and_long_notes_end_to_end(
    kaban: FakeKaban, folder: Folder
) -> None:
    oc_board(kaban)
    fake = write_fake_opencode(folder.path)
    folder.config(
        profiles={
            "oc-dev": {
                "adapter": "opencode",
                "command": [str(fake)],
                "reporter": "agent:oc-dev",
                "worktree": False,
                "env": {"FAKE_OC_MODE": "bad-chars"},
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


def test_opencode_parallel_worktrees_on_same_repo(
    kaban: FakeKaban, folder: Folder
) -> None:
    oc_board(kaban)
    repo = init_repo(folder.path / "repos" / "shared")
    fake = write_fake_opencode(folder.path)
    folder.config(
        profiles={
            "oc-dev": {
                "adapter": "opencode",
                "command": [str(fake)],
                "reporter": "agent:oc-dev",
                "repos_dir": str(folder.path / "repos"),
                "worktree": True,
                "max_parallel": 2,
                "cleanup_worktree": "on-done",
                "env": {"FAKE_OC_COMMIT": "parallel.txt"},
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


def test_opencode_worktree_summary_with_long_response_stays_within_cap(
    kaban: FakeKaban, folder: Folder
) -> None:
    oc_board(kaban)
    init_repo(folder.path / "repos" / "demo")
    fake = write_fake_opencode(folder.path)
    folder.config(
        profiles={
            "oc-dev": {
                "adapter": "opencode",
                "command": [str(fake)],
                "reporter": "agent:oc-dev",
                "repos_dir": str(folder.path / "repos"),
                "worktree": True,
                "cleanup_worktree": "on-done",
                "env": {
                    "FAKE_OC_COMMIT": "oc-big.txt",
                    "FAKE_OC_RESPONSE_LEN": "5000",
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
    assert "oc-big.txt" in run["note"]
