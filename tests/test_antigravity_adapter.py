"""Headless Antigravity adapter: config, JSON parsing, worktrees & dispatch."""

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

from kaban_dispatcher.adapters.antigravity import (
    AntigravityAdapter,
    build_argv,
    parse_antigravity_result,
)
from kaban_dispatcher.adapters.base import ExitInfo, StartFailed
from kaban_dispatcher.adapters.command import command_env
from kaban_dispatcher.adapters.router import AdapterRouter
from kaban_dispatcher.config import ConfigError, load_config, settings_json
from kaban_dispatcher.log import Log
from kaban_dispatcher.rundir import create_run_dir
from kaban_dispatcher.worktree import WorktreeInfo
from tests.conftest import Folder, make_token, toml_text, wait_for
from tests.fake_kaban import FakeKaban, workflow_w
from tests.test_adapter import context
from tests.test_worktree import git, init_repo

FAKE_AGY_SCRIPT = """\
import json
import os
import subprocess
import sys
import urllib.request
from pathlib import Path

mode = os.environ.get("FAKE_AGY_MODE", "success")
fmt = "stream-json"
if "--output-format" in sys.argv:
    idx = sys.argv.index("--output-format")
    if idx + 1 < len(sys.argv):
        fmt = sys.argv[idx + 1]
if os.environ.get("FAKE_AGY_FORMAT"):
    fmt = os.environ["FAKE_AGY_FORMAT"]


def emit_event(obj):
    print(json.dumps(obj), flush=True)


def emit_result(result_obj, conv_id="conv-ok"):
    if fmt == "stream-json":
        emit_event({"event": "init", "conversation_id": conv_id})
        flood = int(os.environ.get("FAKE_AGY_FLOOD_LINES", "0"))
        if flood > 0:
            pad = "x" * 100
            for i in range(flood):
                emit_event({
                    "event": "step_update",
                    "step": i + 1,
                    "status": "RUNNING",
                    "detail": pad,
                })
        else:
            emit_event({
                "event": "step_update",
                "step": 1,
                "status": "RUNNING",
                "detail": "Working on card",
            })
        emit_event({"event": "result", "result": result_obj})
    else:
        emit_event(result_obj)


record_dir = os.environ.get("FAKE_AGY_RECORD")
if record_dir:
    card_tag = os.environ.get("KABAN_CARD", "x")
    rec_path = Path(record_dir) / f"call-{card_tag}-{os.getpid()}.json"
    rec_path.write_text(json.dumps({
        "argv": sys.argv[1:],
        "cwd": os.getcwd(),
        "home": os.environ.get("HOME"),
        "env": {k: v for k, v in os.environ.items() if k.startswith("KABAN_")},
    }))

if os.environ.get("FAKE_AGY_STDERR"):
    sys.stderr.write(os.environ["FAKE_AGY_STDERR"] + "\\n")
    sys.stderr.flush()

if os.environ.get("FAKE_AGY_COMMIT"):
    fname = os.environ["FAKE_AGY_COMMIT"]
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
        "question": "Which target branch should be used?",
        "note": "Need branch confirmation.",
    }).encode()
    headers = {"Content-Type": "application/json"}
    if os.environ.get("KABAN_TOKEN"):
        headers["Authorization"] = f"Bearer {os.environ['KABAN_TOKEN']}"
    req = urllib.request.Request(url, data=body, headers=headers, method="POST")
    with urllib.request.urlopen(req, timeout=5) as resp:
        resp.read()
    emit_result({
        "conversation_id": "conv-1",
        "status": "SUCCESS",
        "response": "Asked user a question.",
        "duration_seconds": 1.2,
        "num_turns": 1,
        "usage": {},
    }, conv_id="conv-1")
    sys.exit(0)

if mode == "error":
    emit_result({
        "conversation_id": "",
        "status": "ERROR",
        "response": "",
        "error": "Model request failed: quota exhausted",
        "finished_reason": "error",
    }, conv_id="")
    sys.exit(1)

if mode == "startup-crash":
    sys.stderr.write("fatal: failed to initialize runtime\\n")
    sys.stderr.flush()
    sys.exit(2)

if mode == "bad-chars":
    raw_resp = "done\\x00\\x07\\x1b[32m\\tpart1\\npart2 " + ("z" * 4500)
    emit_result({
        "conversation_id": "conv-2",
        "status": "SUCCESS",
        "response": raw_resp,
        "duration_seconds": 0.9,
        "num_turns": 2,
        "usage": {},
    }, conv_id="conv-2")
    sys.exit(0)

response_text = os.environ.get("FAKE_AGY_RESPONSE", "Implemented changes cleanly.")
if os.environ.get("FAKE_AGY_RESPONSE_LEN"):
    response_text = "A" * int(os.environ["FAKE_AGY_RESPONSE_LEN"])
emit_result({
    "conversation_id": "conv-ok",
    "status": "SUCCESS",
    "response": response_text,
    "duration_seconds": 2.4,
    "num_turns": 3,
    "usage": {"input_tokens": 120, "output_tokens": 45},
})
sys.exit(0)
"""


def write_fake_agy(folder: Path, name: str = "fake-agy") -> Path:
    path = folder / name
    path.write_text(f"#!{sys.executable}\n{FAKE_AGY_SCRIPT}")
    path.chmod(0o755)
    return path


# -- config validation & serialization ----------------------------------------


def test_antigravity_config_defaults_and_settings_json(tmp_path: Path) -> None:
    (tmp_path / "skills").mkdir()
    repos_dir = tmp_path / "repos"
    repo = init_repo(repos_dir / "demo")
    cfg = tmp_path / "dispatcher.toml"
    cfg.write_text(
        'actor = "dispatcher"\n'
        "[profiles.agy]\n"
        'adapter = "antigravity"\n'
        'reporter = "agent:agy"\n'
        'model = "gemini-3-pro"\n'
        'effort = "high"\n'
        'mode = "accept-edits"\n'
        "sandbox = true\n"
        "skip_permissions = false\n"
        'repos_dir = "repos"\n'
        "worktree = true\n"
        'base_branch = "main"\n'
        'cleanup_worktree = "on-done"\n'
        "[profiles.agy.repos]\n"
        '"org/demo" = "repos/demo"\n'
        "[profiles.cmd]\n"
        f'command = ["{sys.executable}"]\n'
        'reporter = "agent:cmd"\n'
    )
    settings, _ = load_config(cfg)
    p = settings.profiles["agy"]
    assert p.adapter == "antigravity"
    assert p.command == ("agy",)
    assert p.model == "gemini-3-pro"
    assert p.effort == "high"
    assert p.mode == "accept-edits"
    assert p.sandbox is True
    assert p.skip_permissions is False
    assert p.repos_dir == repos_dir
    assert p.repos == {"org/demo": repo}
    assert p.worktree is True
    assert p.base_branch == "main"
    assert p.cleanup_worktree == "on-done"

    serialized = settings_json(settings)["profiles"]["agy"]
    assert serialized["adapter"] == "antigravity"
    assert serialized["command"] == ["agy"]
    assert serialized["mode"] == "accept-edits"
    assert serialized["sandbox"] is True
    assert serialized["skip_permissions"] is False
    assert serialized["repos"] == {"org/demo": str(repo)}
    assert "permission_mode" not in serialized
    assert "allowed_tools" not in serialized
    assert "max_budget_usd" not in serialized

    # Command profile serialization remains exact (no adapter-specific keys).
    cmd_serialized = settings_json(settings)["profiles"]["cmd"]
    assert "adapter" not in cmd_serialized
    assert "mode" not in cmd_serialized
    assert "sandbox" not in cmd_serialized
    assert "skip_permissions" not in cmd_serialized

    # Every serialized key is also documented in README.md.
    readme = (Path(__file__).parent.parent / "README.md").read_text()
    for key in serialized:
        assert f"{key} = " in readme or f"`{key}`" in readme, key


def test_antigravity_minimal_defaults(tmp_path: Path) -> None:
    (tmp_path / "skills").mkdir()
    cfg = tmp_path / "dispatcher.toml"
    cfg.write_text(
        'actor = "dispatcher"\n'
        "[profiles.agy]\n"
        'adapter = "antigravity"\n'
        'reporter = "agent:agy"\n'
    )
    settings, _ = load_config(cfg)
    p = settings.profiles["agy"]
    assert p.command == ("agy",)
    assert p.model is None
    assert p.effort is None
    assert p.mode is None
    assert p.sandbox is False
    assert p.skip_permissions is False
    assert p.worktree is True
    assert p.cleanup_worktree == "on-done"


@pytest.mark.parametrize(
    ("overrides", "expected_key"),
    [
        # Cross-adapter rejections: Claude-only keys on antigravity.
        (
            {"adapter": "antigravity", "permission_mode": "auto"},
            "profiles.p.permission_mode",
        ),
        (
            {"adapter": "antigravity", "allowed_tools": ["Read"]},
            "profiles.p.allowed_tools",
        ),
        (
            {"adapter": "antigravity", "max_budget_usd": 5.0},
            "profiles.p.max_budget_usd",
        ),
        # Cross-adapter rejections: Antigravity-only keys on command and claude.
        ({"adapter": "command", "mode": "auto"}, "profiles.p.mode"),
        ({"adapter": "command", "sandbox": True}, "profiles.p.sandbox"),
        (
            {"adapter": "command", "skip_permissions": True},
            "profiles.p.skip_permissions",
        ),
        ({"adapter": "claude", "mode": "auto"}, "profiles.p.mode"),
        ({"adapter": "claude", "sandbox": True}, "profiles.p.sandbox"),
        (
            {"adapter": "claude", "skip_permissions": True},
            "profiles.p.skip_permissions",
        ),
        # Invalid antigravity key values.
        ({"adapter": "antigravity", "mode": "yolo"}, "profiles.p.mode"),
        ({"adapter": "antigravity", "sandbox": "yes"}, "profiles.p.sandbox"),
        (
            {"adapter": "antigravity", "skip_permissions": 1},
            "profiles.p.skip_permissions",
        ),
        ({"adapter": "antigravity", "effort": "turbo"}, "profiles.p.effort"),
        ({"adapter": "antigravity", "worktree": "yes"}, "profiles.p.worktree"),
        ({"adapter": "antigravity", "base_branch": "-bad"}, "profiles.p.base_branch"),
        (
            {"adapter": "antigravity", "cleanup_worktree": "soon"},
            "profiles.p.cleanup_worktree",
        ),
        ({"adapter": "antigravity", "repos_dir": "missing"}, "profiles.p.repos_dir"),
        (
            {"adapter": "antigravity", "repos": {"a/b": "missing"}},
            "profiles.p.repos.a/b",
        ),
    ],
)
def test_antigravity_config_validation_errors(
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


def test_build_argv_flags_and_folded_prompt(tmp_path: Path) -> None:
    (tmp_path / "skills").mkdir()
    fake = write_fake_agy(tmp_path)
    cfg = tmp_path / "dispatcher.toml"
    cfg.write_text(
        toml_text(
            {
                "actor": "dispatcher",
                "profiles": {
                    "a": {
                        "adapter": "antigravity",
                        "command": [str(fake)],
                        "reporter": "agent:a",
                        "model": "gemini-3-pro",
                        "effort": "xhigh",
                        "mode": "plan",
                        "sandbox": True,
                        "skip_permissions": True,
                        "worktree": False,
                    },
                    "minimal": {
                        "adapter": "antigravity",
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
        branch="kaban/build/task-0001/r1",
    )
    ctx = context(
        run_dir,
        profile=settings.profiles["a"],
        card_json={"id": "task-0001", "title": "Add adapter", "repo": "org/demo"},
    )
    argv = build_argv(ctx, settings.config_dir, wt, wt.worktree)
    assert argv[0] == str(fake)
    assert argv[argv.index("--output-format") + 1] == "stream-json"
    assert argv[argv.index("--add-dir") + 1] == str(run_dir)
    assert argv[argv.index("--model") + 1] == "gemini-3-pro"
    assert argv[argv.index("--effort") + 1] == "xhigh"
    assert argv[argv.index("--mode") + 1] == "plan"
    assert "--sandbox" in argv
    assert "--dangerously-skip-permissions" in argv
    assert "--append-system-prompt" not in argv

    prompt = argv[argv.index("-p") + 1]
    assert "running non-interactively under kaban-dispatcher" in prompt
    assert str(wt.worktree) in prompt
    assert wt.branch in prompt
    assert "Work on Kaban card task-0007 (Add adapter)" in prompt
    assert str(run_dir / "skill.md") in prompt

    # Minimal profile omits optional flags.
    ctx_min = context(run_dir, profile=settings.profiles["minimal"])
    argv_min = build_argv(ctx_min, settings.config_dir, None, tmp_path)
    for flag in (
        "--model",
        "--effort",
        "--mode",
        "--sandbox",
        "--dangerously-skip-permissions",
    ):
        assert flag not in argv_min

    # command_env preserves HOME for agy runtime config under ~/.gemini/antigravity-cli.
    env = command_env({"PATH": "/usr/bin", "HOME": "/example/home"}, ctx_min)
    assert env["HOME"] == "/example/home"

    # yolo passes --dangerously-skip-permissions (without duplicating it).
    min_prof = settings.profiles["minimal"]
    ctx_yolo = context(run_dir, profile=replace(min_prof, yolo=True))
    argv_yolo = build_argv(ctx_yolo, settings.config_dir, None, tmp_path)
    assert argv_yolo.count("--dangerously-skip-permissions") == 1

    full_prof = settings.profiles["a"]
    ctx_both = context(run_dir, profile=replace(full_prof, yolo=True))
    argv_both = build_argv(ctx_both, settings.config_dir, None, tmp_path)
    assert argv_both.count("--dangerously-skip-permissions") == 1


# -- JSON parsing & sanitization ----------------------------------------------


def test_parse_antigravity_result_variants() -> None:
    ok_base = ExitInfo(exit_status=0, signal=None, seconds=1.5)
    ok = parse_antigravity_result(
        json.dumps(
            {
                "conversation_id": "conv-123",
                "status": "SUCCESS",
                "response": "All gates passed.",
                "duration_seconds": 1.5,
                "num_turns": 2,
                "usage": {"input_tokens": 100, "output_tokens": 50},
            }
        ).encode(),
        ok_base,
    )
    assert (ok.reported_state, ok.reported_note, ok.cost_usd) == (
        "done",
        "All gates passed.",
        None,
    )

    # Empty response on SUCCESS falls back cleanly.
    ok_empty = parse_antigravity_result(
        json.dumps({"status": "SUCCESS", "response": "   "}).encode(), ok_base
    )
    assert ok_empty.reported_state == "done"
    assert ok_empty.reported_note == "Completed by antigravity."
    assert ok_empty.cost_usd is None

    # Empty response on SUCCESS with denied_actions reports failed.
    denied = parse_antigravity_result(
        json.dumps(
            {
                "status": "SUCCESS",
                "response": "",
                "denied_actions": [{"action": "command", "display_name": "Bash"}],
            }
        ).encode(),
        ok_base,
    )
    assert denied.reported_state == "failed"
    assert denied.reported_note == "Antigravity stopped with denied actions: Bash"
    assert denied.cost_usd is None

    # ERROR payload reports failed with sanitized error text.
    err_base = ExitInfo(exit_status=1, signal=None, seconds=0.8)
    err = parse_antigravity_result(
        json.dumps(
            {
                "conversation_id": "",
                "status": "ERROR",
                "response": "",
                "error": "Tool execution denied",
                "finished_reason": "error",
            }
        ).encode(),
        err_base,
    )
    assert (err.reported_state, err.reported_note, err.cost_usd) == (
        "failed",
        "Tool execution denied",
        None,
    )

    # ERROR with empty error falls back to response, then fallback string.
    err_resp = parse_antigravity_result(
        json.dumps(
            {"status": "ERROR", "error": "", "response": "Partial failure detail"}
        ).encode(),
        err_base,
    )
    assert (err_resp.reported_state, err_resp.reported_note) == (
        "failed",
        "Partial failure detail",
    )

    err_blank = parse_antigravity_result(
        json.dumps({"status": "ERROR", "error": "", "response": ""}).encode(),
        err_base,
    )
    assert err_blank.reported_state == "failed"
    assert err_blank.reported_note is not None
    assert "exit status 1" in err_blank.reported_note

    # Exit 0 with ERROR status is still failed; exit 1 with SUCCESS status is failed.
    assert (
        parse_antigravity_result(
            json.dumps({"status": "ERROR", "error": "boom"}).encode(), ok_base
        ).reported_state
        == "failed"
    )
    assert (
        parse_antigravity_result(
            json.dumps({"status": "SUCCESS", "response": "oops"}).encode(), err_base
        ).reported_state
        == "failed"
    )

    # Stream-json NDJSON format (init, step_update, result) is parsed cleanly.
    stream_ok = parse_antigravity_result(
        (
            "\n".join(
                [
                    json.dumps({"event": "init", "conversation_id": "conv-s"}),
                    json.dumps({"event": "step_update", "status": "RUNNING"}),
                    json.dumps(
                        {
                            "event": "result",
                            "result": {
                                "conversation_id": "conv-s",
                                "status": "SUCCESS",
                                "response": "Streamed OK.",
                            },
                        }
                    ),
                ]
            )
            + "\n"
        ).encode(),
        ok_base,
    )
    assert (stream_ok.reported_state, stream_ok.reported_note, stream_ok.cost_usd) == (
        "done",
        "Streamed OK.",
        None,
    )

    # Stream-json denied_actions with empty response reports failed.
    stream_denied = parse_antigravity_result(
        (
            json.dumps(
                {
                    "event": "result",
                    "result": {
                        "status": "SUCCESS",
                        "response": "",
                        "denied_actions": [{"action": "shell", "display_name": "Run"}],
                    },
                }
            )
            + "\n"
        ).encode(),
        ok_base,
    )
    assert stream_denied.reported_state == "failed"
    assert stream_denied.reported_note == "Antigravity stopped with denied actions: Run"

    # Stream-json without a result event (even with status on step_update) is ignored.
    stream_incomplete = parse_antigravity_result(
        (
            json.dumps({"event": "init", "conversation_id": "conv-x"})
            + "\n"
            + json.dumps({"event": "step_update", "status": "RUNNING"})
            + "\n"
        ).encode(),
        ok_base,
    )
    assert stream_incomplete == ok_base

    # Empty stdout, malformed JSON, unrelated JSON, and signals leave info unchanged.
    assert parse_antigravity_result(b"", err_base) == err_base
    assert parse_antigravity_result(b"not json at all\n", err_base) == err_base
    assert parse_antigravity_result(b'{"hello": "world"}', err_base) == err_base
    sig_info = ExitInfo(exit_status=None, signal="SIGTERM", seconds=1.0)
    assert (
        parse_antigravity_result(
            json.dumps({"status": "SUCCESS", "response": "ok"}).encode(), sig_info
        )
        == sig_info
    )


def test_parse_antigravity_result_redacts_tokens_and_truncates() -> None:
    token = make_token()
    raw_text = f"\x00\x07\x1bstart\t\n{token} " + ("x" * 4500)
    parsed = parse_antigravity_result(
        json.dumps({"status": "SUCCESS", "response": raw_text}).encode(),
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


# -- router & check & spawn-failure worktree abort ----------------------------


def test_antigravity_router_check_binary_git_and_repos(tmp_path: Path) -> None:
    (tmp_path / "skills").mkdir()
    not_a_repo = tmp_path / "plain"
    not_a_repo.mkdir()
    cfg = tmp_path / "dispatcher.toml"
    cfg.write_text(
        toml_text(
            {
                "actor": "dispatcher",
                "profiles": {
                    "a": {
                        "adapter": "antigravity",
                        "command": ["no-such-agy-binary"],
                        "reporter": "agent:a",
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
    keys = [error.key for error in router.check(settings.profiles["a"])]
    assert "profiles.a.command[0]" in keys
    assert "profiles.a.worktree" in keys
    assert "profiles.a.repos.org/plain" in keys


def test_antigravity_spawn_failure_aborts_worktree_and_branch(tmp_path: Path) -> None:
    repo = init_repo(tmp_path / "repo")
    (tmp_path / "skills").mkdir()
    missing_bin = tmp_path / "vanished-agy"
    cfg = tmp_path / "dispatcher.toml"
    cfg.write_text(
        toml_text(
            {
                "actor": "dispatcher",
                "profiles": {
                    "a": {
                        "adapter": "antigravity",
                        "command": [str(missing_bin)],
                        "reporter": "agent:a",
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
        profile=settings.profiles["a"],
        card_json={"id": "task-0001", "repo": "org/repo", "ai_budget_usd": None},
        state_dir=tmp_path / "state",
    )
    adapter = AntigravityAdapter(
        Log(io.StringIO()), settings.config_dir, dict(os.environ)
    )
    with pytest.raises(StartFailed):
        asyncio.run(adapter.start(ctx))
    assert not (tmp_path / "state" / "worktrees" / "build-task-0001-r1").exists()
    assert git(repo, "branch", "--list", "kaban/*") == ""


# -- full dispatcher integration with FakeKaban -------------------------------


def agy_board(kaban: FakeKaban) -> None:
    kaban.create_board("build", workflow_w(lane_work={"runner": "agy-dev"}))


def test_antigravity_dispatch_success_stderr_and_worktree_cleanup(
    kaban: FakeKaban, folder: Folder
) -> None:
    agy_board(kaban)
    repo = init_repo(folder.path / "repos" / "demo")
    fake = write_fake_agy(folder.path)
    records = folder.path / "agy-calls"
    records.mkdir()
    folder.config(
        profiles={
            "agy-dev": {
                "adapter": "antigravity",
                "command": [str(fake)],
                "reporter": "agent:agy-dev",
                "model": "gemini-3-pro",
                "effort": "medium",
                "mode": "auto",
                "sandbox": True,
                "repos_dir": str(folder.path / "repos"),
                "worktree": True,
                "cleanup_worktree": "on-done",
                "env": {
                    "FAKE_AGY_RECORD": str(records),
                    "FAKE_AGY_STDERR": "WARN: noisy stderr warning",
                    "FAKE_AGY_COMMIT": "agy-feature.txt",
                },
            }
        }
    )
    program = folder.run()
    program.wait_line("sweep.finished", timeout=5)
    card = kaban.card_in(
        "build", "work", title="Build with agy", repo="org/demo", change="agy-feat"
    )
    wait_for(lambda: kaban.card_lane("build", card) == "review", timeout=8)
    run = kaban.runs("build", card)[0]
    assert run["state"] == "done"
    assert run["note"].startswith("Implemented changes cleanly.\n\nBranch: ")
    assert f"kaban/build/{card}/agy-feat-r1 (1 commit)" in run["note"]
    assert "agy-feature.txt" in run["note"]
    assert len(run["note"]) <= 4000
    assert run.get("cost_usd") is None

    # Stderr did not corrupt antigravity-result.json, while output.log captured both.
    call = json.loads(next(records.glob("call-*.json")).read_text())
    assert call["home"] == os.environ.get("HOME")
    assert "--sandbox" in call["argv"]
    assert call["argv"][call["argv"].index("--mode") + 1] == "auto"
    assert call["argv"][call["argv"].index("--output-format") + 1] == "stream-json"
    run_dir = Path(call["env"]["KABAN_RUN_DIR"])
    result_file = run_dir / "antigravity-result.json"
    assert stat.S_IMODE(result_file.stat().st_mode) == 0o600
    events = [json.loads(line) for line in result_file.read_text().splitlines()]
    assert [ev["event"] for ev in events] == ["init", "step_update", "result"]
    assert events[-1]["result"]["status"] == "SUCCESS"
    output_log = (run_dir / "output.log").read_text()
    assert "WARN: noisy stderr warning" in output_log
    assert '"event": "step_update"' in output_log
    assert '"status": "SUCCESS"' in output_log

    # Clean worktree directory was removed under on-done, branch + commit kept.
    wt_meta = json.loads((run_dir / "worktree.json").read_text())
    assert not Path(wt_meta["worktree"]).exists()
    assert git(repo, "branch", "--list", wt_meta["branch"]) != ""
    assert git(repo, "show", f"{wt_meta['branch']}:agy-feature.txt") == f"by {card}"


def test_antigravity_dispatch_error_and_retains_worktree(
    kaban: FakeKaban, folder: Folder
) -> None:
    agy_board(kaban)
    init_repo(folder.path / "repos" / "demo")
    fake = write_fake_agy(folder.path)
    folder.config(
        profiles={
            "agy-dev": {
                "adapter": "antigravity",
                "command": [str(fake)],
                "reporter": "agent:agy-dev",
                "repos_dir": str(folder.path / "repos"),
                "worktree": True,
                "cleanup_worktree": "on-done",
                "env": {"FAKE_AGY_MODE": "error"},
            }
        }
    )
    program = folder.run()
    program.wait_line("sweep.finished", timeout=5)
    card = kaban.card_in("build", "work", repo="demo")
    wait_for(lambda: kaban.card_lane("build", card) == "broken", timeout=8)
    run = kaban.runs("build", card)[0]
    assert run["state"] == "failed"
    assert "quota exhausted" in run["note"]
    assert (folder.path / "state" / "worktrees" / f"build-{card}-r1").is_dir()


def test_antigravity_startup_crash_falls_back_to_exit_cause(
    kaban: FakeKaban, folder: Folder
) -> None:
    agy_board(kaban)
    fake = write_fake_agy(folder.path)
    folder.config(
        profiles={
            "agy-dev": {
                "adapter": "antigravity",
                "command": [str(fake)],
                "reporter": "agent:agy-dev",
                "worktree": False,
                "env": {"FAKE_AGY_MODE": "startup-crash"},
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


def test_antigravity_agent_self_report_takes_precedence(
    kaban: FakeKaban, folder: Folder
) -> None:
    agy_board(kaban)
    fake = write_fake_agy(folder.path)
    folder.config(
        profiles={
            "agy-dev": {
                "adapter": "antigravity",
                "command": [str(fake)],
                "reporter": "agent:agy-dev",
                "worktree": False,
                "env": {"FAKE_AGY_MODE": "self-needs-input"},
            }
        }
    )
    program = folder.run()
    program.wait_line("sweep.finished", timeout=5)
    card = kaban.card_in("build", "work")
    wait_for(lambda: kaban.card_lane("build", card) == "asked", timeout=8)
    run = kaban.runs("build", card)[0]
    assert run["state"] == "needs-input"
    assert run["ended_by"] == "agent:agy-dev"
    assert run["question"] == "Which target branch should be used?"
    assert run["note"] == "Need branch confirmation."


def test_antigravity_sanitizes_control_chars_and_long_notes_end_to_end(
    kaban: FakeKaban, folder: Folder
) -> None:
    agy_board(kaban)
    fake = write_fake_agy(folder.path)
    folder.config(
        profiles={
            "agy-dev": {
                "adapter": "antigravity",
                "command": [str(fake)],
                "reporter": "agent:agy-dev",
                "worktree": False,
                "env": {"FAKE_AGY_MODE": "bad-chars"},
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


def test_antigravity_parallel_worktrees_on_same_repo(
    kaban: FakeKaban, folder: Folder
) -> None:
    agy_board(kaban)
    repo = init_repo(folder.path / "repos" / "shared")
    fake = write_fake_agy(folder.path)
    folder.config(
        profiles={
            "agy-dev": {
                "adapter": "antigravity",
                "command": [str(fake)],
                "reporter": "agent:agy-dev",
                "repos_dir": str(folder.path / "repos"),
                "worktree": True,
                "max_parallel": 2,
                "cleanup_worktree": "on-done",
                "env": {"FAKE_AGY_COMMIT": "parallel.txt"},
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


def test_antigravity_stream_json_survives_truncation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import kaban_dispatcher.adapters.antigravity as agy_mod

    # Shrink stdout capture cap so even antigravity-result.json truncates mid-stream.
    monkeypatch.setattr(agy_mod, "_MIN_STDOUT_CAPTURE", 512)
    monkeypatch.setattr(agy_mod, "_MAX_STDOUT_CAPTURE", 1024)

    (tmp_path / "skills").mkdir()
    fake = write_fake_agy(tmp_path)
    cfg = tmp_path / "dispatcher.toml"
    cfg.write_text(
        toml_text(
            {
                "actor": "dispatcher",
                "profiles": {
                    "a": {
                        "adapter": "antigravity",
                        "command": [str(fake)],
                        "reporter": "agent:a",
                        "worktree": False,
                        "output_limit": 1024,
                        "env": {
                            "FAKE_AGY_FLOOD_LINES": "40",
                            "FAKE_AGY_RESPONSE": "Result after heavy streaming.",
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
        profile=settings.profiles["a"],
        card_json={"id": "task-0001"},
        state_dir=tmp_path / "state",
    )
    stream = io.StringIO()
    adapter = AntigravityAdapter(Log(stream), settings.config_dir, dict(os.environ))

    async def main() -> ExitInfo:
        handle = await adapter.start(ctx)
        return await handle.wait()

    info = asyncio.run(main())
    assert info.exit_status == 0
    assert info.reported_state == "done"
    assert info.reported_note == "Result after heavy streaming."
    assert '"output.truncated"' in stream.getvalue()
    # Both output.log and antigravity-result.json were truncated before the result line.
    assert "Result after heavy streaming." not in (
        run_dir / "antigravity-result.json"
    ).read_text(errors="replace")


def test_antigravity_worktree_summary_with_long_response_stays_within_cap(
    kaban: FakeKaban, folder: Folder
) -> None:
    agy_board(kaban)
    init_repo(folder.path / "repos" / "demo")
    fake = write_fake_agy(folder.path)
    folder.config(
        profiles={
            "agy-dev": {
                "adapter": "antigravity",
                "command": [str(fake)],
                "reporter": "agent:agy-dev",
                "repos_dir": str(folder.path / "repos"),
                "worktree": True,
                "cleanup_worktree": "on-done",
                "env": {
                    "FAKE_AGY_COMMIT": "agy-big.txt",
                    "FAKE_AGY_RESPONSE_LEN": "5000",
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
    assert "agy-big.txt" in run["note"]
