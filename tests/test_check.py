"""`--check`: findings, exit statuses, and nothing written anywhere."""

import time
from pathlib import Path
from typing import Any

from tests.conftest import Folder
from tests.fake_kaban import FakeKaban, workflow_w
from tests.test_cli import free_port
from tests.test_start import Tokens


def check(folder: Folder, **config: Any) -> tuple[int, list[dict[str, object]]]:
    folder.config(**config)
    program = folder.run("--check")
    status = program.wait(timeout=10)
    return status, program.lines()


def findings(lines: list[dict[str, object]], event: str) -> list[dict[str, object]]:
    return [line for line in lines if line["event"] == event]


def test_a_clean_check(build: FakeKaban, folder: Folder) -> None:
    card = build.card_in("build", "work")
    began = time.monotonic()
    status, lines = check(folder)
    assert status == 0 and time.monotonic() - began < 5
    assert build.seen("POST") == []
    assert build.runs("build", card) == []
    assert folder.standin.starts() == []
    assert not (folder.path / "state").exists()
    (ok,) = [line for line in findings(lines, "check.ok") if line["board"] == "build"]
    assert ok["subject"] == "board"
    for line in lines[1:-1]:
        event = str(line["event"])
        assert event.startswith("check.") or event == "server.reachable", event
    assert (lines[0]["event"], lines[-1]["event"]) == (
        "dispatcher.started",
        "dispatcher.stopped",
    )


def test_a_served_lane_whose_skill_is_missing(build: FakeKaban, folder: Folder) -> None:
    (folder.path / "skills" / "do-work.md").unlink()
    status, lines = check(folder)
    assert status == 6
    (problem,) = findings(lines, "check.problem")
    assert (problem["board"], problem["lane"], problem["reason"]) == (
        "build",
        "work",
        "skill-missing",
    )


def test_check_with_nested_skill_md(build: FakeKaban, folder: Folder) -> None:
    (folder.path / "skills" / "do-work.md").unlink()
    nested = folder.path / "skills" / "do-work"
    nested.mkdir()
    (nested / "SKILL.md").write_text("# Do work\n")
    status, lines = check(folder)
    assert status == 0
    assert findings(lines, "check.problem") == []


def test_check_with_multi_dir_skills_dirs_and_missing_reports_all_paths(
    build: FakeKaban, folder: Folder
) -> None:
    work_skills = folder.path / "work-skills"
    shared_skills = folder.path / "shared-skills"
    work_skills.mkdir()
    shared_skills.mkdir()
    (shared_skills / "do-work").mkdir()
    (shared_skills / "do-work" / "SKILL.md").write_text("# Shared do-work\n")

    status, lines = check(folder, skills_dirs=[str(work_skills), str(shared_skills)])
    assert status == 0
    assert findings(lines, "check.problem") == []

    # Remove the skill and verify --check reports every searched path in order.
    (shared_skills / "do-work" / "SKILL.md").unlink()
    status, lines = check(folder, skills_dirs=[str(work_skills), str(shared_skills)])
    assert status == 6
    (problem,) = findings(lines, "check.problem")
    assert (problem["board"], problem["lane"], problem["reason"]) == (
        "build",
        "work",
        "skill-missing",
    )
    message = str(problem["message"])
    expected_paths = [
        str(work_skills / "do-work" / "SKILL.md"),
        str(work_skills / "do-work.md"),
        str(shared_skills / "do-work" / "SKILL.md"),
        str(shared_skills / "do-work.md"),
    ]
    positions = [message.index(path) for path in expected_paths]
    assert positions == sorted(positions)


def test_not_a_dispatcher_where_a_lane_is_served(
    build: FakeKaban, folder: Folder
) -> None:
    status, lines = check(folder, actor="dispatcher-3")
    assert status == 6
    (problem,) = findings(lines, "check.problem")
    assert (problem["board"], problem["reason"]) == ("build", "not-dispatcher")


def test_a_named_board_that_does_not_exist(build: FakeKaban, folder: Folder) -> None:
    status, lines = check(folder, boards=["build", "nosuch"])
    assert status == 0
    notes = findings(lines, "check.note")
    assert [(n["board"], n["reason"]) for n in notes] == [("nosuch", "board-missing")]
    assert findings(lines, "check.problem") == []


def test_an_unused_profile_is_only_noted(build: FakeKaban, folder: Folder) -> None:
    unused = {
        "command": [str(folder.standin.path)],
        "reporter": "agent:unused",
    }
    status, lines = check(folder, profiles={"unused": unused})
    assert status == 0
    notes = findings(lines, "check.note")
    assert [(n["profile"], n["reason"]) for n in notes] == [
        ("unused", "profile-unused")
    ]


def test_check_with_the_server_down(folder: Folder) -> None:
    began = time.monotonic()
    status, _lines = check(folder, server={"url": f"http://127.0.0.1:{free_port()}"})
    assert status == 4
    assert time.monotonic() - began < 2 + 2


def test_check_with_a_refused_token(tmp_path: Path) -> None:
    tokens = Tokens()
    kaban = FakeKaban(tokens={tokens.owner: "owner"}).start()
    kaban.create_board("build")
    folder = Folder(tmp_path / "F", kaban)
    try:
        status, lines = check(folder)
        assert status == 5
        assert findings(lines, "token.refused")
        assert kaban.seen("POST") == []
    finally:
        kaban.stop()


def test_check_missing_reporter_token_when_identity_on(tmp_path: Path) -> None:
    tokens = Tokens()
    kaban = FakeKaban(
        tokens={
            tokens.dispatcher: "dispatcher",
            tokens.agent: "agent:stand-in",
            tokens.owner: "owner",
        }
    ).start()
    kaban.create_board("build")
    folder = Folder(tmp_path / "F", kaban)
    try:
        (folder.path / "d.token").write_text(tokens.dispatcher)
        status, lines = check(
            folder, server={"url": kaban.url, "token_file": "d.token"}
        )
        assert status == 6
        (problem,) = findings(lines, "check.problem")
        assert (problem["subject"], problem["reason"]) == (
            "profile",
            "reporter-token-missing",
        )
        assert "stand-in" in str(problem["message"])
        assert "reporter_token_file" in str(problem["message"])
    finally:
        kaban.stop()


def test_check_with_reporter_token_when_identity_on(tmp_path: Path) -> None:
    tokens = Tokens()
    kaban = FakeKaban(
        tokens={
            tokens.dispatcher: "dispatcher",
            tokens.agent: "agent:stand-in",
            tokens.owner: "owner",
        }
    ).start()
    kaban.create_board("build")
    folder = Folder(tmp_path / "F", kaban)
    try:
        (folder.path / "d.token").write_text(tokens.dispatcher)
        (folder.path / "a.token").write_text(tokens.agent)
        status, lines = check(
            folder,
            server={"url": kaban.url, "token_file": "d.token"},
            profile={"reporter_token_file": "a.token"},
        )
        assert status == 0
        assert findings(lines, "check.problem") == []
    finally:
        kaban.stop()


def test_check_with_token_ref_when_identity_on(tmp_path: Path) -> None:
    tokens = Tokens()
    kaban = FakeKaban(
        tokens={
            tokens.dispatcher: "dispatcher",
            tokens.agent: "agent:stand-in",
            tokens.owner: "owner",
        }
    ).start()
    kaban.create_board("build")
    folder = Folder(tmp_path / "F", kaban)
    try:
        folder.config(
            server={"url": kaban.url, "token_ref": "env:D_TOKEN"},
            profile={"reporter_token_ref": "env:A_TOKEN"},
        )
        program = folder.run(
            "--check",
            env={"D_TOKEN": tokens.dispatcher, "A_TOKEN": tokens.agent},
        )
        status = program.wait(timeout=10)
        lines = program.lines()
        assert status == 0
        assert findings(lines, "check.problem") == []
    finally:
        kaban.stop()


def test_check_with_server_token_and_identity_off_is_only_noted(
    build: FakeKaban, folder: Folder
) -> None:
    from tests.conftest import make_token

    (folder.path / "d.token").write_text(make_token())
    status, lines = check(folder, server={"url": build.url, "token_file": "d.token"})
    assert status == 0
    assert findings(lines, "check.problem") == []
    notes = findings(lines, "check.note")
    assert [(n["profile"], n["reason"]) for n in notes] == [
        ("stand-in", "reporter-token-missing")
    ]


def test_check_skills_by_type_validates_only_served_routes(
    kaban: FakeKaban, folder: Folder
) -> None:
    wf = workflow_w(
        lane_work={
            "skill": "amy-process",
            "runner": "stand-in",
            "skills_by_type": {
                "slack-amy": "amy-slack-intake",
                "duty:*": {"skill": "amy-ritual"},
                "inbox:email": {
                    "skill": "amy-untrusted-triage",
                    "runner": "amy-untrusted",
                },
            },
        },
        lane_other={
            "skill": "do-work",
            "runner": "elsewhere",
            "skills_by_type": {
                "urgent": {"skill": "urgent-work", "runner": "urgent-runner"},
            },
        },
    )
    kaban.create_board("build", wf)
    (folder.path / "skills" / "amy-process.md").write_text("Fallback.\n")
    (folder.path / "skills" / "amy-slack-intake.md").write_text("Slack.\n")
    (folder.path / "skills" / "amy-ritual.md").write_text("Ritual.\n")
    # Note: `amy-untrusted-triage` is NOT present, and `stand-in` does not serve it.
    status, lines = check(folder)
    assert status == 0
    assert findings(lines, "check.problem") == []

    # Missing a skill routed to a served profile fails check.
    (folder.path / "skills" / "amy-ritual.md").unlink()
    status, lines = check(folder)
    assert status == 6
    (problem,) = findings(lines, "check.problem")
    assert (problem["board"], problem["lane"], problem["reason"]) == (
        "build",
        "work",
        "skill-missing",
    )
    assert "amy-ritual" in str(problem["message"])

    # A profile used ONLY via skills_by_type (not lane.runner) is not flagged unused.
    (folder.path / "skills" / "urgent-work.md").write_text("Urgent.\n")
    (folder.path / "skills" / "amy-ritual.md").write_text("Ritual.\n")
    urgent_profile = {
        "command": [str(folder.standin.path), "{card}", "{run}"],
        "reporter": "agent:urgent-runner",
    }
    status, lines = check(folder, profiles={"urgent-runner": urgent_profile})
    assert status == 0
    assert findings(lines, "check.problem") == []
    assert [
        n for n in findings(lines, "check.note") if n.get("reason") == "profile-unused"
    ] == []


def test_check_default_runner_slug_skill_and_unknown_key_warning(
    kaban: FakeKaban, folder: Folder
) -> None:
    wf = workflow_w(
        lane_work={"skill": None, "runner": None},
        lane_other={"skill": None, "runner": "elsewhere"},
    )
    kaban.create_board("build", wf)
    cfg = folder.path / "check-shared.toml"
    cfg.write_text(
        f'url = "{kaban.url}"\n'
        f'skills = ["{folder.path / "skills"}"]\n'
        f'state_dir = "{folder.path / "state"}"\n'
        'bogus_setting = "ignored"\n'
        "[agents]\n"
        'harness = "command"\n'
        f'command = ["{folder.standin.path}", "{{card}}", "{{run}}"]\n'
    )

    # Without skills/work.md, default skill (`work` = lane slug) is reported missing.
    prog = folder.run("--check", config=cfg)
    assert prog.wait(timeout=10) == 6
    lines = prog.lines()
    assert [w["key"] for w in findings(lines, "config.unknown_key")] == [
        "bogus_setting"
    ]
    problems = findings(lines, "check.problem")
    assert {(p["board"], p["lane"], p["reason"]) for p in problems} == {
        ("build", "work", "skill-missing"),
        ("build", "other", "skill-missing"),
    }
    assert any("work" in str(p["message"]) for p in problems)

    # Create skills/work.md -> both work and other (falling back to default) pass.
    # Synthesized `outside-text` is not flagged profile-unused.
    (folder.path / "skills" / "work.md").write_text("Work.\n")
    (folder.path / "skills" / "other.md").write_text("Other.\n")
    prog2 = folder.run("--check", config=cfg)
    assert prog2.wait(timeout=10) == 0
    lines2 = prog2.lines()
    assert findings(lines2, "check.problem") == []
    assert [
        n for n in findings(lines2, "check.note") if n.get("reason") == "profile-unused"
    ] == []
