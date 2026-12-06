"""Per-card git worktree manager: repo resolution, isolation, locking and cleanup."""

import asyncio
import json
import stat
import subprocess
from pathlib import Path
from typing import Any

import pytest

from kaban_dispatcher.adapters.base import StartFailed
from kaban_dispatcher.config import Profile
from kaban_dispatcher.worktree import (
    WorktreeInfo,
    WorktreeManager,
    is_git_repo,
    resolve_repo,
)


def git(cwd: Path, *args: str) -> str:
    done = subprocess.run(
        ["git", "-C", str(cwd), *args],
        capture_output=True,
        text=True,
        check=True,
    )
    return done.stdout.strip()


def init_repo(path: Path) -> Path:
    path.mkdir(parents=True, exist_ok=True)
    git(path, "init", "-b", "main")
    git(path, "config", "user.name", "Test Bot")
    git(path, "config", "user.email", "bot@example.invalid")
    (path / "README.md").write_text("hello\n")
    git(path, "add", "README.md")
    git(path, "commit", "-m", "initial")
    return path


def make_profile(**overrides: Any) -> Profile:
    values: dict[str, Any] = {
        "name": "claude-dev",
        "command": ("claude",),
        "reporter": "agent:claude-dev",
        "reporter_token_file": None,
        "workdir": None,
        "timeout": 60,
        "max_parallel": 2,
        "output_limit": 1_048_576,
        "env": {},
        "adapter": "claude",
    }
    values.update(overrides)
    return Profile(**values)


def test_resolve_repo_order_and_fallbacks(tmp_path: Path) -> None:
    repos_dir = tmp_path / "repos"
    mapped = init_repo(tmp_path / "mapped-repo")
    nested = init_repo(repos_dir / "org" / "nested")
    leaf = init_repo(repos_dir / "solo")
    fallback = init_repo(tmp_path / "fallback")

    profile = make_profile(
        repos={"explicit/app": mapped},
        repos_dir=repos_dir,
        workdir=fallback,
    )
    assert resolve_repo(profile, {"repo": "explicit/app"}) == mapped.resolve()
    assert resolve_repo(profile, {"repo": "org/nested"}) == nested.resolve()
    assert resolve_repo(profile, {"repo": "other-org/solo"}) == leaf.resolve()
    assert resolve_repo(profile, {"repo": "solo"}) == leaf.resolve()
    assert resolve_repo(profile, {"repo": None}) == fallback.resolve()
    assert resolve_repo(make_profile(), {"repo": None}) is None
    assert is_git_repo(mapped) and not is_git_repo(tmp_path)


@pytest.mark.parametrize(
    "bad_repo",
    [
        "../outside",
        "org/../../outside",
        "/etc/passwd",
        "~/secret",
        "a\\b",
        ".",
        "org//name",
        "bad\x00name",
    ],
)
def test_resolve_repo_rejects_path_traversal(tmp_path: Path, bad_repo: str) -> None:
    repos_dir = tmp_path / "repos"
    repos_dir.mkdir()
    init_repo(tmp_path / "outside")
    profile = make_profile(repos_dir=repos_dir)
    with pytest.raises(StartFailed):
        resolve_repo(profile, {"repo": bad_repo})


def test_resolve_repo_rejects_symlink_escape(tmp_path: Path) -> None:
    repos_dir = tmp_path / "repos"
    repos_dir.mkdir()
    outside = init_repo(tmp_path / "outside")
    (repos_dir / "escape").symlink_to(outside)
    profile = make_profile(repos_dir=repos_dir)
    with pytest.raises(StartFailed):
        resolve_repo(profile, {"repo": "escape"})


def test_resolve_repo_one_level_deeper_single_ambiguous_and_escape(
    tmp_path: Path,
) -> None:
    repos_dir = tmp_path / "repos"
    databeets_repo = init_repo(repos_dir / "databeets" / "kaban")
    # Plain directory with same leaf name (no .git) does not create ambiguity.
    (repos_dir / "notes" / "kaban").mkdir(parents=True)
    # Out-of-tree symlinked org directory is skipped safely.
    outside_org = tmp_path / "outside-org"
    init_repo(outside_org / "kaban")
    (repos_dir / "escape-org").symlink_to(outside_org)

    profile = make_profile(repos_dir=repos_dir)
    assert resolve_repo(profile, {"repo": "kaban"}) == databeets_repo.resolve()
    assert resolve_repo(profile, {"repo": "other/kaban"}) == databeets_repo.resolve()

    # Ambiguous matches across two subdirectories raise StartFailed naming both.
    second_repo = init_repo(repos_dir / "kachok" / "kaban")
    with pytest.raises(StartFailed) as ambiguous:
        resolve_repo(profile, {"repo": "kaban"})
    assert str(databeets_repo.resolve()) in ambiguous.value.reason
    assert str(second_repo.resolve()) in ambiguous.value.reason

    # Symlink escape inside a valid child org dir is still rejected.
    outside_repo = init_repo(tmp_path / "outside-secret")
    (repos_dir / "databeets" / "secret").symlink_to(outside_repo)
    with pytest.raises(StartFailed, match="escapes repos_dir"):
        resolve_repo(profile, {"repo": "secret"})


def test_create_worktree_writes_metadata_and_branch(tmp_path: Path) -> None:
    repo = init_repo(tmp_path / "repo")
    state_dir = tmp_path / "state"
    run_dir = tmp_path / "run"
    run_dir.mkdir()
    mgr = WorktreeManager()

    info = asyncio.run(
        mgr.create(
            repo,
            state_dir,
            "build",
            "task-0001",
            "r1",
            None,
            run_dir=run_dir,
            change="add-widget",
        )
    )
    assert info.worktree == state_dir / "worktrees" / "build-task-0001-r1"
    assert info.worktree.is_dir()
    assert info.branch == "kaban/build/task-0001/add-widget-r1"
    assert git(info.worktree, "rev-parse", "--abbrev-ref", "HEAD") == info.branch
    meta_path = run_dir / "worktree.json"
    assert stat.S_IMODE(meta_path.stat().st_mode) == 0o600
    assert json.loads(meta_path.read_text()) == {
        "repo": str(repo.resolve()),
        "worktree": str(info.worktree),
        "branch": info.branch,
    }


def test_parallel_worktree_creation_same_repo(tmp_path: Path) -> None:
    repo = init_repo(tmp_path / "repo")
    state_dir = tmp_path / "state"
    mgr = WorktreeManager()

    async def main() -> None:
        infos = await asyncio.gather(
            *(
                mgr.create(repo, state_dir, "build", f"task-{i:04d}", "r1", "HEAD")
                for i in range(1, 5)
            )
        )
        assert len({info.worktree for info in infos}) == 4
        assert len({info.branch for info in infos}) == 4
        for info in infos:
            assert info.worktree.is_dir()
            assert (info.worktree / "README.md").read_text() == "hello\n"

    asyncio.run(main())


def test_cleanup_on_done_clean_vs_dirty_and_failed(tmp_path: Path) -> None:
    repo = init_repo(tmp_path / "repo")
    state_dir = tmp_path / "state"
    mgr = WorktreeManager()

    async def main() -> None:
        # 1. Clean done with a commit: worktree removed, branch + commit preserved.
        clean = await mgr.create(repo, state_dir, "build", "task-0001", "r1")
        (clean.worktree / "feature.txt").write_text("done\n")
        git(clean.worktree, "add", "feature.txt")
        git(clean.worktree, "commit", "-m", "feat")
        assert await mgr.cleanup(clean, "done", "on-done") is True
        assert not clean.worktree.exists()
        assert git(repo, "branch", "--list", clean.branch) != ""
        assert git(repo, "show", f"{clean.branch}:feature.txt") == "done"

        # 2. Dirty done: worktree kept so uncommitted edits are not lost.
        dirty = await mgr.create(repo, state_dir, "build", "task-0002", "r1")
        (dirty.worktree / "uncommitted.txt").write_text("wip\n")
        assert await mgr.cleanup(dirty, "done", "on-done") is False
        assert dirty.worktree.exists()

        # 3. Failed run: worktree kept under on-done.
        failed = await mgr.create(repo, state_dir, "build", "task-0003", "r1")
        assert await mgr.cleanup(failed, "failed", "on-done") is False
        assert failed.worktree.exists()

    asyncio.run(main())


def test_cleanup_always_never_and_abort(tmp_path: Path) -> None:
    repo = init_repo(tmp_path / "repo")
    state_dir = tmp_path / "state"
    mgr = WorktreeManager()

    async def main() -> None:
        # always with commit + dirty file -> worktree removed, branch kept.
        committed = await mgr.create(repo, state_dir, "build", "task-0001", "r1")
        (committed.worktree / "a.txt").write_text("a\n")
        git(committed.worktree, "add", "a.txt")
        git(committed.worktree, "commit", "-m", "add a")
        (committed.worktree / "dirty.txt").write_text("dirty\n")
        assert await mgr.cleanup(committed, "failed", "always") is True
        assert not committed.worktree.exists()
        assert git(repo, "branch", "--list", committed.branch) != ""

        # always with no commits -> worktree and empty branch removed.
        empty = await mgr.create(repo, state_dir, "build", "task-0002", "r1")
        assert await mgr.cleanup(empty, "failed", "always") is True
        assert not empty.worktree.exists()
        assert git(repo, "branch", "--list", empty.branch) == ""

        # never -> worktree stays even on clean done.
        kept = await mgr.create(repo, state_dir, "build", "task-0003", "r1")
        assert await mgr.cleanup(kept, "done", "never") is False
        assert kept.worktree.exists()

        # abort -> removes both worktree and branch.
        aborted = await mgr.create(repo, state_dir, "build", "task-0004", "r1")
        await mgr.abort(aborted)
        assert not aborted.worktree.exists()
        assert git(repo, "branch", "--list", aborted.branch) == ""

    asyncio.run(main())


def test_create_fails_on_unknown_base_branch(tmp_path: Path) -> None:
    repo = init_repo(tmp_path / "repo")
    mgr = WorktreeManager()
    with pytest.raises(StartFailed, match="worktree add failed"):
        asyncio.run(
            mgr.create(repo, tmp_path / "state", "build", "task-0001", "r1", "no-ref")
        )


def test_diff_summary_commits_uncommitted_truncation_and_missing(
    tmp_path: Path,
) -> None:
    repo = init_repo(tmp_path / "repo")
    state_dir = tmp_path / "state"
    mgr = WorktreeManager()

    async def main() -> None:
        info = await mgr.create(repo, state_dir, "build", "task-0001", "r1")

        # 0 commits, clean tree.
        empty = await mgr.diff_summary(info)
        assert empty == f"Branch: {info.branch} (0 commits)"

        # 1 commit adding a file.
        (info.worktree / "alpha.txt").write_text("line1\nline2\n")
        git(info.worktree, "add", "alpha.txt")
        git(info.worktree, "commit", "-m", "add alpha")
        one = await mgr.diff_summary(info)
        assert one is not None
        assert one.startswith(f"Branch: {info.branch} (1 commit)\n")
        assert "alpha.txt" in one
        assert "1 file changed" in one

        # Uncommitted change appears in Uncommitted block.
        (info.worktree / "wip.txt").write_text("draft\n")
        dirty = await mgr.diff_summary(info)
        assert dirty is not None
        assert "Uncommitted:" in dirty
        assert "?? wip.txt" in dirty

        # Huge diff is truncated safely to <= 800 chars.
        for i in range(40):
            fname = f"very_long_module_name_number_{i:02d}_implementation.py"
            (info.worktree / fname).write_text(f"val = {i}\n")
        git(info.worktree, "add", ".")
        git(info.worktree, "commit", "-m", "add many files")
        huge = await mgr.diff_summary(info)
        assert huge is not None
        assert len(huge) <= 800
        assert huge.endswith("...")
        assert f"Branch: {info.branch} (2 commits)" in huge

        # Missing or non-git worktree returns None without raising.
        missing = WorktreeInfo(
            repo=repo,
            worktree=tmp_path / "no-such-dir",
            branch="kaban/build/task-0009/r1",
            base_commit=info.base_commit,
        )
        assert await mgr.diff_summary(missing) is None

        plain = tmp_path / "plain"
        plain.mkdir()
        not_git = WorktreeInfo(
            repo=repo,
            worktree=plain,
            branch="kaban/build/task-0009/r1",
            base_commit=info.base_commit,
        )
        assert await mgr.diff_summary(not_git) is None

    asyncio.run(main())
