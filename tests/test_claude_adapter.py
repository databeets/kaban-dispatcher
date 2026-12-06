"""Headless Claude Code adapter: config, JSON parsing, budget, worktrees & dispatch."""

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

from kaban_dispatcher.adapters.base import ExitInfo, StartFailed
from kaban_dispatcher.adapters.claude import (
    ClaudeAdapter,
    append_worktree_summary,
    build_argv,
    parse_claude_result,
    sanitize_note,
)
from kaban_dispatcher.adapters.router import AdapterRouter
from kaban_dispatcher.api import KabanApi
from kaban_dispatcher.config import ConfigError, load_config, settings_json
from kaban_dispatcher.log import Log
from kaban_dispatcher.model import parse_card
from kaban_dispatcher.rundir import create_run_dir
from tests.conftest import Folder, make_token, toml_text, wait_for
from tests.fake_kaban import FakeKaban, workflow_w
from tests.test_adapter import context
from tests.test_worktree import git, init_repo

FAKE_CLAUDE_SCRIPT = """\
import json
import os
import subprocess
import sys
import urllib.request
from pathlib import Path

mode = os.environ.get("FAKE_CLAUDE_MODE", "success")
record_dir = os.environ.get("FAKE_CLAUDE_RECORD")
if record_dir:
    card_tag = os.environ.get("KABAN_CARD", "x")
    rec_path = Path(record_dir) / f"call-{card_tag}-{os.getpid()}.json"
    rec_path.write_text(json.dumps({
        "argv": sys.argv[1:],
        "cwd": os.getcwd(),
        "env": {k: v for k, v in os.environ.items() if k.startswith("KABAN_")},
    }))

if os.environ.get("FAKE_CLAUDE_STDERR"):
    sys.stderr.write(os.environ["FAKE_CLAUDE_STDERR"] + "\\n")
    sys.stderr.flush()

if os.environ.get("FAKE_CLAUDE_COMMIT"):
    fname = os.environ["FAKE_CLAUDE_COMMIT"]
    Path(fname).write_text(f"by {os.environ.get('KABAN_CARD', '')}\\n")
    subprocess.run(["git", "add", fname], check=True, stdout=subprocess.DEVNULL)
    subprocess.run(
        ["git", "commit", "-m", f"work on {fname}"],
        check=True,
        stdout=subprocess.DEVNULL,
    )

if os.environ.get("FAKE_CLAUDE_DIRTY"):
    Path("dirty.tmp").write_text("uncommitted\\n")

if mode == "self-needs-input":
    url = (
        f"{os.environ['KABAN_URL']}/api/v1/boards/{os.environ['KABAN_BOARD']}"
        f"/cards/{os.environ['KABAN_CARD']}/runs/{os.environ['KABAN_RUN']}/report"
    )
    body = json.dumps({
        "actor": os.environ["KABAN_ACTOR"],
        "state": "needs-input",
        "question": "Which API version?",
        "note": "Waiting for clarification.",
    }).encode()
    headers = {"Content-Type": "application/json"}
    if os.environ.get("KABAN_TOKEN"):
        headers["Authorization"] = f"Bearer {os.environ['KABAN_TOKEN']}"
    req = urllib.request.Request(url, data=body, headers=headers, method="POST")
    with urllib.request.urlopen(req, timeout=5) as resp:
        resp.read()
    print(json.dumps({
        "type": "result",
        "subtype": "success",
        "is_error": False,
        "total_cost_usd": 0.05,
        "result": "Asked user a question.",
    }))
    sys.exit(0)

if mode == "budget-error":
    print(json.dumps({
        "type": "result",
        "subtype": "error_max_budget_usd",
        "is_error": True,
        "total_cost_usd": 1.25,
        "errors": ["Exceeded USD budget (1.00)"],
        "result": "",
    }))
    sys.exit(1)

if mode == "bad-chars":
    raw_note = "ok\\x00\\x07\\x1b[31m\\tline1\\nline2 " + ("x" * 4500)
    print(json.dumps({
        "type": "result",
        "subtype": "success",
        "is_error": False,
        "total_cost_usd": 0.019,
        "result": raw_note,
    }))
    sys.exit(0)

result_text = os.environ.get("FAKE_CLAUDE_RESULT", "Implemented changes cleanly.")
if os.environ.get("FAKE_CLAUDE_RESULT_LEN"):
    result_text = "R" * int(os.environ["FAKE_CLAUDE_RESULT_LEN"])
print(json.dumps({
    "type": "result",
    "subtype": "success",
    "is_error": False,
    "total_cost_usd": float(os.environ.get("FAKE_CLAUDE_COST", "0.042")),
    "result": result_text,
}))
sys.exit(0)
"""


def write_fake_claude(folder: Path, name: str = "fake-claude") -> Path:
    path = folder / name
    path.write_text(f"#!{sys.executable}\n{FAKE_CLAUDE_SCRIPT}")
    path.chmod(0o755)
    return path


# -- model & config -----------------------------------------------------------


def test_parse_card_repo_and_change() -> None:
    card = parse_card(
        {
            "id": "task-0001",
            "board": "build",
            "lane": "work",
            "lane_revision": 2,
            "depends_on": [],
            "run": None,
            "ai_budget_usd": 3.5,
            "repo": "org/demo",
            "change": "add-adapter",
        }
    )
    assert card.repo == "org/demo"
    assert card.change == "add-adapter"
    minimal = parse_card(
        {
            "id": "task-0002",
            "board": "build",
            "lane": "work",
            "lane_revision": 1,
            "depends_on": [],
            "run": None,
        }
    )
    assert minimal.repo is None and minimal.change is None


def test_claude_config_defaults_and_settings_json(tmp_path: Path) -> None:
    (tmp_path / "skills").mkdir()
    repos_dir = tmp_path / "repos"
    repo = init_repo(repos_dir / "demo")
    cfg = tmp_path / "dispatcher.toml"
    cfg.write_text(
        'actor = "dispatcher"\n'
        "[profiles.coder]\n"
        'adapter = "claude"\n'
        'reporter = "agent:coder"\n'
        'model = "claude-sonnet-4-6"\n'
        'effort = "high"\n'
        'permission_mode = "acceptEdits"\n'
        'allowed_tools = ["Read", "Edit", "Bash(git *)"]\n'
        "max_budget_usd = 4.5\n"
        'repos_dir = "repos"\n'
        "worktree = true\n"
        'base_branch = "main"\n'
        'cleanup_worktree = "on-done"\n'
        "[profiles.coder.repos]\n"
        '"org/demo" = "repos/demo"\n'
    )
    settings, _ = load_config(cfg)
    p = settings.profiles["coder"]
    assert p.adapter == "claude"
    assert p.command == ("claude",)
    assert p.model == "claude-sonnet-4-6"
    assert p.effort == "high"
    assert p.permission_mode == "acceptEdits"
    assert p.allowed_tools == ("Read", "Edit", "Bash(git *)")
    assert p.max_budget_usd == 4.5
    assert p.repos_dir == repos_dir
    assert p.repos == {"org/demo": repo}
    assert p.worktree is True
    assert p.base_branch == "main"
    assert p.cleanup_worktree == "on-done"

    serialized = settings_json(settings)["profiles"]["coder"]
    assert serialized["adapter"] == "claude"
    assert serialized["command"] == ["claude"]
    assert serialized["repos"] == {"org/demo": str(repo)}
    assert serialized["cleanup_worktree"] == "on-done"

    # Every serialized key is also documented in README.md.
    readme = (Path(__file__).parent.parent / "README.md").read_text()
    for key in serialized:
        assert f"{key} = " in readme or f"`{key}`" in readme, key


@pytest.mark.parametrize(
    ("overrides", "expected_key"),
    [
        ({"adapter": "unknown"}, "profiles.p.adapter"),
        ({"adapter": "command", "model": "x"}, "profiles.p.model"),
        ({"adapter": "command", "worktree": False}, "profiles.p.worktree"),
        ({"adapter": "claude", "effort": "turbo"}, "profiles.p.effort"),
        (
            {"adapter": "claude", "permission_mode": "yolo"},
            "profiles.p.permission_mode",
        ),
        ({"adapter": "claude", "max_budget_usd": 0}, "profiles.p.max_budget_usd"),
        ({"adapter": "claude", "max_budget_usd": -1}, "profiles.p.max_budget_usd"),
        ({"adapter": "claude", "max_budget_usd": 100_001}, "profiles.p.max_budget_usd"),
        ({"adapter": "claude", "max_budget_usd": True}, "profiles.p.max_budget_usd"),
        ({"adapter": "claude", "worktree": "yes"}, "profiles.p.worktree"),
        ({"adapter": "claude", "base_branch": "-bad"}, "profiles.p.base_branch"),
        (
            {"adapter": "claude", "cleanup_worktree": "soon"},
            "profiles.p.cleanup_worktree",
        ),
        ({"adapter": "claude", "repos_dir": "missing"}, "profiles.p.repos_dir"),
        ({"adapter": "claude", "repos": {"a/b": "missing"}}, "profiles.p.repos.a/b"),
        ({"adapter": "claude", "allowed_tools": [""]}, "profiles.p.allowed_tools[0]"),
    ],
)
def test_claude_config_validation_errors(
    tmp_path: Path, overrides: dict[str, Any], expected_key: str
) -> None:
    (tmp_path / "skills").mkdir(exist_ok=True)
    profile: dict[str, Any] = {"reporter": "agent:p"}
    if overrides.get("adapter") != "claude":
        profile["command"] = [sys.executable]
    profile.update(overrides)
    path = tmp_path / "dispatcher.toml"
    path.write_text(toml_text({"actor": "dispatcher", "profiles": {"p": profile}}))
    with pytest.raises(ConfigError) as caught:
        load_config(path)
    assert caught.value.key == expected_key


def test_claude_adapter_check_binary_git_and_repos(tmp_path: Path) -> None:
    (tmp_path / "skills").mkdir()
    not_a_repo = tmp_path / "plain"
    not_a_repo.mkdir()
    fake = write_fake_claude(tmp_path)
    cfg = tmp_path / "dispatcher.toml"
    cfg.write_text(
        toml_text(
            {
                "actor": "dispatcher",
                "profiles": {
                    "c": {
                        "adapter": "claude",
                        "command": [str(fake)],
                        "reporter": "agent:c",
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
    errors = router.check(settings.profiles["c"])
    keys = [error.key for error in errors]
    assert "profiles.c.worktree" in keys  # git not on restricted PATH
    assert "profiles.c.repos.org/plain" in keys


# -- JSON parsing & note sanitization -----------------------------------------


def test_parse_claude_result_success_budget_error_and_sanitization() -> None:
    base = ExitInfo(exit_status=0, signal=None, seconds=1.2)
    ok = parse_claude_result(
        json.dumps(
            {
                "type": "result",
                "subtype": "success",
                "is_error": False,
                "total_cost_usd": 0.125,
                "result": "All tests pass.",
            }
        ).encode(),
        base,
    )
    assert (ok.reported_state, ok.reported_note, ok.cost_usd) == (
        "done",
        "All tests pass.",
        0.125,
    )

    err = parse_claude_result(
        json.dumps(
            {
                "type": "result",
                "subtype": "error_max_budget_usd",
                "is_error": True,
                "total_cost_usd": 2.5,
                "errors": ["Exceeded USD budget"],
                "result": "",
            }
        ).encode(),
        ExitInfo(exit_status=1, signal=None, seconds=3.0),
    )
    assert err.reported_state == "failed"
    assert err.cost_usd == 2.5
    assert err.reported_note is not None
    assert "error_max_budget_usd" in err.reported_note
    assert "Exceeded USD budget" in err.reported_note

    # Negative or out-of-range cost ignored.
    bad_cost = parse_claude_result(
        json.dumps(
            {
                "type": "result",
                "subtype": "success",
                "is_error": False,
                "total_cost_usd": -5,
                "result": "Done",
            }
        ).encode(),
        base,
    )
    assert bad_cost.cost_usd is None

    # Signal exit does not report done.
    sig = parse_claude_result(
        json.dumps(
            {"type": "result", "subtype": "success", "is_error": False}
        ).encode(),
        ExitInfo(exit_status=None, signal="SIGKILL", seconds=1.0),
    )
    assert sig.reported_state is None


def test_sanitize_note_strips_cc_truncates_and_hides_tokens() -> None:
    token = make_token()
    dirty = f"\x00\x07\x1bhello\t\nworld {token} " + ("a" * 4500)
    cleaned = sanitize_note(dirty, fallback="fallback")
    assert len(cleaned) <= 4000
    assert "\x00" not in cleaned and "\x07" not in cleaned and "\x1b" not in cleaned
    assert "\t\n" in cleaned
    assert token not in cleaned
    assert "kaban_[hidden]" in cleaned
    assert sanitize_note("   \x00\x07  ", fallback="fallback") == "fallback"


def test_append_worktree_summary_preserves_footer_within_cap() -> None:
    token = make_token()
    footer = (
        "Branch: kaban/build/task-0001/r1 (1 commit)\n app.py | 4 ++++\n 1 file changed"
    )
    long_body = sanitize_note("m" * 5000, fallback="ok")
    combined = append_worktree_summary(long_body, footer)
    assert len(combined) <= 4000
    assert combined.endswith(f"\n\n{footer}")
    assert append_worktree_summary("hello", None) == "hello"
    assert append_worktree_summary("hello", "   ") == "hello"
    redacted = append_worktree_summary("ok", f"Branch: b\n{token}")
    assert token not in redacted and "kaban_[hidden]" in redacted


def test_argv_budget_precedence_and_flags(tmp_path: Path) -> None:
    (tmp_path / "skills").mkdir()
    fake = write_fake_claude(tmp_path)
    cfg = tmp_path / "dispatcher.toml"
    cfg.write_text(
        toml_text(
            {
                "actor": "dispatcher",
                "profiles": {
                    "c": {
                        "adapter": "claude",
                        "command": [str(fake)],
                        "reporter": "agent:c",
                        "model": "claude-sonnet-4-6",
                        "effort": "medium",
                        "permission_mode": "dontAsk",
                        "allowed_tools": ["Read", "Edit"],
                        "max_budget_usd": 3.0,
                        "worktree": False,
                    }
                },
            }
        )
    )
    settings, _ = load_config(cfg)
    prof = settings.profiles["c"]

    # Card budget overrides profile max_budget_usd.
    ctx_card = context(
        tmp_path / "run1",
        profile=prof,
        card_json={"id": "task-0001", "title": "Fix bug", "ai_budget_usd": 7.25},
    )
    argv1 = build_argv(ctx_card, settings.config_dir, None, tmp_path)
    assert argv1[argv1.index("--max-budget-usd") + 1] == "7.25"
    assert argv1[argv1.index("--model") + 1] == "claude-sonnet-4-6"
    assert argv1[argv1.index("--effort") + 1] == "medium"
    assert argv1[argv1.index("--permission-mode") + 1] == "dontAsk"
    assert argv1[argv1.index("--allowedTools") + 1] == "Read,Edit"
    assert "--no-session-persistence" in argv1
    assert argv1[argv1.index("--output-format") + 1] == "json"

    # Without card budget, falls back to profile max_budget_usd.
    ctx_fallback = context(
        tmp_path / "run2",
        profile=prof,
        card_json={"id": "task-0002", "title": "Fix bug", "ai_budget_usd": None},
    )
    argv2 = build_argv(ctx_fallback, settings.config_dir, None, tmp_path)
    assert argv2[argv2.index("--max-budget-usd") + 1] == "3.0"
    assert "--dangerously-skip-permissions" not in argv2

    # yolo passes --dangerously-skip-permissions only when permission_mode is unset.
    yolo_no_pm = context(
        tmp_path / "run3",
        profile=replace(prof, permission_mode=None, yolo=True),
    )
    argv_yolo = build_argv(yolo_no_pm, settings.config_dir, None, tmp_path)
    assert "--dangerously-skip-permissions" in argv_yolo
    assert "--permission-mode" not in argv_yolo

    yolo_with_pm = context(
        tmp_path / "run4",
        profile=replace(prof, permission_mode="dontAsk", yolo=True),
    )
    argv_pm = build_argv(yolo_with_pm, settings.config_dir, None, tmp_path)
    assert argv_pm[argv_pm.index("--permission-mode") + 1] == "dontAsk"
    assert "--dangerously-skip-permissions" not in argv_pm


def test_api_report_omits_cost_and_question_on_running(build: FakeKaban) -> None:
    card = build.card_in("build", "work")
    api = KabanApi(build.url, None, 2)

    async def main() -> None:
        await api.claim("build", card, "dispatcher", 2, "agent:stand-in")
        await api.report(
            "build",
            card,
            "r1",
            "dispatcher",
            "running",
            "ignored",
            cost_usd=1.0,
            question="ignored?",
        )
        await api.report(
            "build",
            card,
            "r1",
            "dispatcher",
            "done",
            "finished",
            cost_usd=0.25,
        )

    asyncio.run(main())
    reports = [
        req.body for req in build.seen("POST") if req.path.endswith("/runs/r1/report")
    ]
    assert reports == [
        {"actor": "dispatcher", "state": "running"},
        {"actor": "dispatcher", "state": "done", "note": "finished", "cost_usd": 0.25},
    ]


def test_spawn_failure_aborts_worktree_and_branch(tmp_path: Path) -> None:
    repo = init_repo(tmp_path / "repo")
    (tmp_path / "skills").mkdir()
    missing_bin = tmp_path / "vanished-claude"
    cfg = tmp_path / "dispatcher.toml"
    cfg.write_text(
        toml_text(
            {
                "actor": "dispatcher",
                "profiles": {
                    "c": {
                        "adapter": "claude",
                        "command": [str(missing_bin)],
                        "reporter": "agent:c",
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
        profile=settings.profiles["c"],
        card_json={"id": "task-0001", "repo": "org/repo", "ai_budget_usd": None},
        state_dir=tmp_path / "state",
    )
    adapter = ClaudeAdapter(Log(io.StringIO()), settings.config_dir, dict(os.environ))
    with pytest.raises(StartFailed):
        asyncio.run(adapter.start(ctx))
    assert not (tmp_path / "state" / "worktrees" / "build-task-0001-r1").exists()
    assert git(repo, "branch", "--list", "kaban/*") == ""


# -- full dispatcher integration with FakeKaban -------------------------------


def claude_board(kaban: FakeKaban) -> None:
    kaban.create_board("build", workflow_w(lane_work={"runner": "claude-dev"}))


def test_claude_dispatch_success_stderr_and_worktree_cleanup(
    kaban: FakeKaban, folder: Folder
) -> None:
    claude_board(kaban)
    repo = init_repo(folder.path / "repos" / "demo")
    fake = write_fake_claude(folder.path)
    records = folder.path / "claude-calls"
    records.mkdir()
    folder.config(
        profiles={
            "claude-dev": {
                "adapter": "claude",
                "command": [str(fake)],
                "reporter": "agent:claude-dev",
                "repos_dir": str(folder.path / "repos"),
                "worktree": True,
                "cleanup_worktree": "on-done",
                "max_budget_usd": 2.0,
                "env": {
                    "FAKE_CLAUDE_RECORD": str(records),
                    "FAKE_CLAUDE_STDERR": "WARN: noisy stderr message",
                    "FAKE_CLAUDE_COMMIT": "feature.txt",
                    "FAKE_CLAUDE_COST": "0.042",
                },
            }
        }
    )
    program = folder.run()
    program.wait_line("sweep.finished", timeout=5)
    card = kaban.card_in(
        "build", "work", title="Build feature", repo="org/demo", change="feat-x"
    )
    wait_for(lambda: kaban.card_lane("build", card) == "review", timeout=8)
    run = kaban.runs("build", card)[0]
    assert run["state"] == "done"
    assert run["cost_usd"] == 0.042
    assert run["note"].startswith("Implemented changes cleanly.\n\nBranch: ")
    assert f"kaban/build/{card}/feat-x-r1 (1 commit)" in run["note"]
    assert "feature.txt" in run["note"]
    assert len(run["note"]) <= 4000

    # Stderr did not corrupt claude-result.json, while output.log captured both.
    call = json.loads(next(records.glob("call-*.json")).read_text())
    run_dir = Path(call["env"]["KABAN_RUN_DIR"])
    result_file = run_dir / "claude-result.json"
    assert stat.S_IMODE(result_file.stat().st_mode) == 0o600
    assert json.loads(result_file.read_text())["total_cost_usd"] == 0.042
    output_log = (run_dir / "output.log").read_text()
    assert "WARN: noisy stderr message" in output_log
    assert '"total_cost_usd"' in output_log

    # Clean worktree directory was removed under on-done, branch + commit kept.
    wt_meta = json.loads((run_dir / "worktree.json").read_text())
    assert not Path(wt_meta["worktree"]).exists()
    assert git(repo, "branch", "--list", wt_meta["branch"]) != ""
    assert git(repo, "show", f"{wt_meta['branch']}:feature.txt") == f"by {card}"


def test_claude_dispatch_budget_error_and_retains_worktree(
    kaban: FakeKaban, folder: Folder
) -> None:
    claude_board(kaban)
    init_repo(folder.path / "repos" / "demo")
    fake = write_fake_claude(folder.path)
    folder.config(
        profiles={
            "claude-dev": {
                "adapter": "claude",
                "command": [str(fake)],
                "reporter": "agent:claude-dev",
                "repos_dir": str(folder.path / "repos"),
                "worktree": True,
                "cleanup_worktree": "on-done",
                "env": {"FAKE_CLAUDE_MODE": "budget-error"},
            }
        }
    )
    program = folder.run()
    program.wait_line("sweep.finished", timeout=5)
    card = kaban.card_in("build", "work", repo="demo")
    wait_for(lambda: kaban.card_lane("build", card) == "broken", timeout=8)
    run = kaban.runs("build", card)[0]
    assert run["state"] == "failed"
    assert run["cost_usd"] == 1.25
    assert "error_max_budget_usd" in run["note"]
    assert "Exceeded USD budget" in run["note"]
    assert (folder.path / "state" / "worktrees" / f"build-{card}-r1").is_dir()


def test_claude_agent_self_report_takes_precedence(
    kaban: FakeKaban, folder: Folder
) -> None:
    claude_board(kaban)
    fake = write_fake_claude(folder.path)
    folder.config(
        profiles={
            "claude-dev": {
                "adapter": "claude",
                "command": [str(fake)],
                "reporter": "agent:claude-dev",
                "worktree": False,
                "env": {"FAKE_CLAUDE_MODE": "self-needs-input"},
            }
        }
    )
    program = folder.run()
    program.wait_line("sweep.finished", timeout=5)
    card = kaban.card_in("build", "work")
    wait_for(lambda: kaban.card_lane("build", card) == "asked", timeout=8)
    run = kaban.runs("build", card)[0]
    assert run["state"] == "needs-input"
    assert run["ended_by"] == "agent:claude-dev"
    assert run["question"] == "Which API version?"
    assert run["note"] == "Waiting for clarification."


def test_claude_sanitizes_control_chars_and_long_notes_end_to_end(
    kaban: FakeKaban, folder: Folder
) -> None:
    claude_board(kaban)
    fake = write_fake_claude(folder.path)
    folder.config(
        profiles={
            "claude-dev": {
                "adapter": "claude",
                "command": [str(fake)],
                "reporter": "agent:claude-dev",
                "worktree": False,
                "env": {"FAKE_CLAUDE_MODE": "bad-chars"},
            }
        }
    )
    program = folder.run()
    program.wait_line("sweep.finished", timeout=5)
    card = kaban.card_in("build", "work")
    wait_for(lambda: kaban.card_lane("build", card) == "review", timeout=8)
    run = kaban.runs("build", card)[0]
    assert run["state"] == "done"
    assert run["cost_usd"] == 0.019
    assert len(run["note"]) <= 4000
    assert "\x00" not in run["note"] and "\x07" not in run["note"]
    assert "\tline1\nline2" in run["note"]


def test_claude_parallel_worktrees_on_same_repo(
    kaban: FakeKaban, folder: Folder
) -> None:
    claude_board(kaban)
    repo = init_repo(folder.path / "repos" / "shared")
    fake = write_fake_claude(folder.path)
    folder.config(
        profiles={
            "claude-dev": {
                "adapter": "claude",
                "command": [str(fake)],
                "reporter": "agent:claude-dev",
                "repos_dir": str(folder.path / "repos"),
                "worktree": True,
                "max_parallel": 2,
                "cleanup_worktree": "on-done",
                "env": {"FAKE_CLAUDE_COMMIT": "parallel.txt"},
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


def test_claude_worktree_summary_with_long_response_stays_within_cap(
    kaban: FakeKaban, folder: Folder
) -> None:
    claude_board(kaban)
    init_repo(folder.path / "repos" / "demo")
    fake = write_fake_claude(folder.path)
    folder.config(
        profiles={
            "claude-dev": {
                "adapter": "claude",
                "command": [str(fake)],
                "reporter": "agent:claude-dev",
                "repos_dir": str(folder.path / "repos"),
                "worktree": True,
                "cleanup_worktree": "on-done",
                "env": {
                    "FAKE_CLAUDE_COMMIT": "big-change.txt",
                    "FAKE_CLAUDE_RESULT_LEN": "5000",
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
    assert "big-change.txt" in run["note"]
