"""Skill resolution: `<dir>/<skill>/SKILL.md`, `<dir>/<skill>.md`, and `skills_dirs`."""

import os
from pathlib import Path

import pytest

from kaban_dispatcher.dispatch import (
    MAX_SKILL_BYTES,
    read_skill,
    skill_candidate_paths,
)


def test_none_skill_returns_empty_bytes(tmp_path: Path) -> None:
    assert read_skill(tmp_path, None) == b""
    assert read_skill((tmp_path,), None) == b""


def test_nested_skill_md_resolution(tmp_path: Path) -> None:
    skill_dir = tmp_path / "amy-triage"
    skill_dir.mkdir()
    (skill_dir / "SKILL.md").write_text("# Amy Triage\nRun triage.\n")
    assert read_skill(tmp_path, "amy-triage") == b"# Amy Triage\nRun triage.\n"
    assert read_skill((tmp_path,), "amy-triage") == b"# Amy Triage\nRun triage.\n"


def test_flat_md_backwards_compatibility(tmp_path: Path) -> None:
    (tmp_path / "openspec-propose.md").write_text("Legacy flat skill.\n")
    assert read_skill(tmp_path, "openspec-propose") == b"Legacy flat skill.\n"


def test_skill_md_takes_precedence_over_flat_md_in_same_dir(tmp_path: Path) -> None:
    (tmp_path / "amy-triage.md").write_text("flat version\n")
    nested = tmp_path / "amy-triage"
    nested.mkdir()
    (nested / "SKILL.md").write_text("nested SKILL.md version\n")
    assert read_skill(tmp_path, "amy-triage") == b"nested SKILL.md version\n"


def test_multi_dir_search_order_and_override_precedence(tmp_path: Path) -> None:
    work_dir = tmp_path / "work"
    base_dir = tmp_path / "base"
    work_dir.mkdir()
    base_dir.mkdir()

    # Skill present only in second directory (nested SKILL.md and flat .md).
    (base_dir / "shared-nested").mkdir()
    (base_dir / "shared-nested" / "SKILL.md").write_text("from base nested\n")
    (base_dir / "shared-flat.md").write_text("from base flat\n")

    assert read_skill((work_dir, base_dir), "shared-nested") == b"from base nested\n"
    assert read_skill((work_dir, base_dir), "shared-flat") == b"from base flat\n"

    # First directory nested SKILL.md overrides second directory nested SKILL.md.
    (work_dir / "shared-nested").mkdir()
    (work_dir / "shared-nested" / "SKILL.md").write_text("from work override\n")
    assert read_skill((work_dir, base_dir), "shared-nested") == b"from work override\n"

    # First directory flat .md overrides second directory nested SKILL.md.
    (base_dir / "amy-triage").mkdir()
    (base_dir / "amy-triage" / "SKILL.md").write_text("generic amy-triage\n")
    (work_dir / "amy-triage.md").write_text("work-specific flat amy-triage\n")
    assert (
        read_skill((work_dir, base_dir), "amy-triage")
        == b"work-specific flat amy-triage\n"
    )

    # First directory empty folder (without SKILL.md) falls through to second dir.
    (work_dir / "only-empty-folder").mkdir()
    (work_dir / "only-empty-folder" / "README.md").write_text("not a skill\n")
    (base_dir / "only-empty-folder").mkdir()
    (base_dir / "only-empty-folder" / "SKILL.md").write_text("fallback skill\n")
    assert read_skill((work_dir, base_dir), "only-empty-folder") == b"fallback skill\n"

    # Non-directory entry at <dir>/<skill> falls through to <dir>/<skill>.md.
    (work_dir / "file-named-skill").write_text("not a dir\n")
    (work_dir / "file-named-skill.md").write_text("flat after non-dir\n")
    assert (
        read_skill((work_dir, base_dir), "file-named-skill") == b"flat after non-dir\n"
    )


def test_symlinked_skill_directory_resolves(tmp_path: Path) -> None:
    skills_dir = tmp_path / "skills"
    skills_dir.mkdir()
    external = tmp_path / "external-repo" / "amy-triage"
    external.mkdir(parents=True)
    (external / "SKILL.md").write_text("symlinked skill\n")
    (skills_dir / "amy-triage").symlink_to(external)
    assert read_skill(skills_dir, "amy-triage") == b"symlinked skill\n"


@pytest.mark.parametrize(
    "bad_name",
    [
        "../secret",
        "../../etc/passwd",
        "a/b",
        "a\\b",
        ".",
        "..",
        ".hidden",
        "a..b",
        "/abs",
        "",
        "a b",
    ],
)
def test_path_traversal_and_unsafe_skill_names_rejected(
    tmp_path: Path, bad_name: str
) -> None:
    (tmp_path / "secret.md").write_text("secret\n")
    assert skill_candidate_paths(tmp_path, bad_name) == ()
    assert read_skill(tmp_path, bad_name) is None


def test_skill_candidate_paths_order(tmp_path: Path) -> None:
    d1 = tmp_path / "d1"
    d2 = tmp_path / "d2"
    assert skill_candidate_paths((d1, d2), "amy-triage") == (
        d1 / "amy-triage" / "SKILL.md",
        d1 / "amy-triage.md",
        d2 / "amy-triage" / "SKILL.md",
        d2 / "amy-triage.md",
    )


def test_invalid_skill_files_not_used_or_bypassed(tmp_path: Path) -> None:
    d1 = tmp_path / "d1"
    d2 = tmp_path / "d2"
    d1.mkdir()
    d2.mkdir()
    (d2 / "too-big").mkdir()
    (d2 / "too-big" / "SKILL.md").write_text("fallback\n")
    (d1 / "too-big").mkdir()
    (d1 / "too-big" / "SKILL.md").write_bytes(b"x" * (MAX_SKILL_BYTES + 1))
    assert read_skill((d1, d2), "too-big") is None

    (d1 / "dir-as-file").mkdir()
    (d1 / "dir-as-file" / "SKILL.md").mkdir()
    assert read_skill(d1, "dir-as-file") is None

    (d1 / "broken").mkdir()
    (d1 / "broken" / "SKILL.md").symlink_to(tmp_path / "nonexistent")
    assert read_skill(d1, "broken") is None


@pytest.mark.skipif(os.geteuid() == 0, reason="root ignores file read permissions")
def test_unreadable_override_does_not_fall_back(tmp_path: Path) -> None:
    d1 = tmp_path / "d1"
    d2 = tmp_path / "d2"
    (d1 / "locked").mkdir(parents=True)
    (d2 / "locked").mkdir(parents=True)
    locked = d1 / "locked" / "SKILL.md"
    locked.write_text("secret override\n")
    (d2 / "locked" / "SKILL.md").write_text("fallback\n")
    locked.chmod(0o000)
    try:
        assert read_skill((d1, d2), "locked") is None
    finally:
        locked.chmod(0o600)
