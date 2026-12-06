"""Per-card git worktree management: safe repo resolution, creation and cleanup."""

import asyncio
import contextlib
import json
import os
import re
import shutil
import subprocess
import unicodedata
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from typing import Any

from kaban_dispatcher.adapters.base import StartFailed
from kaban_dispatcher.config import Profile
from kaban_dispatcher.rundir import private_dirs
from kaban_dispatcher.tokens import hide_tokens

_SAFE_PART = re.compile(r"[A-Za-z0-9_-][A-Za-z0-9._-]*")
_SLUG_BAD = re.compile(r"[^A-Za-z0-9._-]+")
_MAX_DIFF_SUMMARY_CHARS = 800


@dataclass(frozen=True)
class WorktreeInfo:
    """An isolated git worktree created for one run."""

    repo: Path
    worktree: Path
    branch: str
    base_commit: str | None = None


def is_git_repo(path: Path) -> bool:
    """True when `path` is a readable git working tree."""
    if not path.is_dir():
        return False
    try:
        done = subprocess.run(
            ["git", "-C", str(path), "rev-parse", "--is-inside-work-tree"],
            capture_output=True,
            text=True,
            timeout=5,
            stdin=subprocess.DEVNULL,
        )
    except OSError, subprocess.SubprocessError:
        return False
    return done.returncode == 0 and done.stdout.strip() == "true"


def _safe_part(text: str, label: str) -> str:
    if _SAFE_PART.fullmatch(text) is None or ".." in text:
        raise StartFailed(f"unsafe {label} name {text!r}")
    return text


def _change_slug(change: str | None) -> str:
    if not change:
        return ""
    slug = _SLUG_BAD.sub("-", change.strip())
    while ".." in slug:
        slug = slug.replace("..", "-")
    slug = slug.strip(".-")[:40].strip(".-")
    return slug


def _branch_name(board: str, card: str, run_id: str, change: str | None) -> str:
    safe_board = _safe_part(board, "board")
    safe_card = _safe_part(card, "card")
    safe_run = _safe_part(run_id, "run")
    slug = _change_slug(change)
    leaf = f"{slug}-{safe_run}" if slug else safe_run
    return f"kaban/{safe_board}/{safe_card}/{leaf}"


def _validate_repo_ref(repo: str) -> None:
    if (
        not repo
        or "\x00" in repo
        or "\\" in repo
        or repo.startswith(("/", "~"))
        or any(unicodedata.category(ch) == "Cc" for ch in repo)
    ):
        raise StartFailed(f"invalid card repo {repo!r}")
    parts = repo.split("/")
    if any(part in ("", ".", "..") for part in parts):
        raise StartFailed(f"invalid card repo {repo!r}")


def _safe_under(repos_dir: Path, relative: str) -> Path | None:
    base = repos_dir.resolve()
    candidate = repos_dir / relative
    if not candidate.exists() and not candidate.is_symlink():
        return None
    resolved = candidate.resolve()
    if resolved == base or not resolved.is_relative_to(base):
        raise StartFailed(f"card repo {relative!r} escapes repos_dir")
    if resolved.is_dir() and (resolved / ".git").exists():
        return resolved
    return None


def _find_repo_one_level_deeper(repos_dir: Path, repo: str, leaf: str) -> Path | None:
    if not repos_dir.is_dir():
        return None
    base = repos_dir.resolve()
    matches: list[Path] = []
    seen_resolved: set[Path] = set()
    try:
        children = sorted(repos_dir.iterdir(), key=lambda p: p.name)
    except OSError:
        return None
    for child in children:
        if not child.is_dir():
            continue
        resolved_child = child.resolve()
        if resolved_child == base or not resolved_child.is_relative_to(base):
            continue
        found = _safe_under(repos_dir, f"{child.name}/{leaf}")
        if found is not None and found not in seen_resolved:
            seen_resolved.add(found)
            matches.append(found)
    if len(matches) == 1:
        return matches[0]
    if len(matches) > 1:
        candidates = ", ".join(str(match) for match in matches)
        raise StartFailed(f"ambiguous card repo {repo!r}: matches {candidates}")
    return None


def resolve_repo(profile: Profile, card_json: Mapping[str, Any]) -> Path | None:
    """Resolve the local git repository for a card, rejecting path traversal."""
    raw_repo = card_json.get("repo")
    repo = raw_repo.strip() if isinstance(raw_repo, str) else ""
    if repo:
        if repo in profile.repos:
            mapped = profile.repos[repo].resolve()
            if not is_git_repo(mapped):
                raise StartFailed(f"configured repo {repo!r} is not a git repository")
            return mapped
        _validate_repo_ref(repo)
        if profile.repos_dir is not None:
            found = _safe_under(profile.repos_dir, repo)
            if found is not None:
                return found
            leaf = PurePosixPath(repo).name
            if "/" in repo:
                found = _safe_under(profile.repos_dir, leaf)
                if found is not None:
                    return found
            found = _find_repo_one_level_deeper(profile.repos_dir, repo, leaf)
            if found is not None:
                return found
    if profile.workdir is not None and (profile.workdir / ".git").exists():
        return profile.workdir.resolve()
    return None


def _write_worktree_json(run_dir: Path, info: WorktreeInfo) -> None:
    data = (
        json.dumps(
            {
                "repo": str(info.repo),
                "worktree": str(info.worktree),
                "branch": info.branch,
            },
            ensure_ascii=False,
            indent=2,
        )
        + "\n"
    ).encode("utf-8")
    path = run_dir / "worktree.json"
    flags = os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_NOFOLLOW
    fd = os.open(path, flags, 0o600)
    try:
        os.fchmod(fd, 0o600)
        view = memoryview(data)
        while view:
            written = os.write(fd, view)
            view = view[written:]
    finally:
        os.close(fd)


class WorktreeManager:
    """Serializes git worktree operations per repository across parallel runs."""

    def __init__(self) -> None:
        self._locks: dict[Path, asyncio.Lock] = {}

    def _lock_for(self, repo_path: Path) -> asyncio.Lock:
        key = repo_path.resolve()
        lock = self._locks.get(key)
        if lock is None:
            lock = asyncio.Lock()
            self._locks[key] = lock
        return lock

    async def _run_git(self, *args: str) -> tuple[int, str, str]:
        try:
            proc = await asyncio.create_subprocess_exec(
                "git",
                *args,
                stdin=asyncio.subprocess.DEVNULL,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            )
            try:
                stdout, stderr = await proc.communicate()
            except BaseException:
                with contextlib.suppress(ProcessLookupError):
                    proc.kill()
                with contextlib.suppress(Exception):
                    await proc.wait()
                raise
        except OSError as error:
            reason = error.strerror or str(error) or type(error).__name__
            raise StartFailed(hide_tokens(f"git failed: {reason}")[:200]) from None
        rc = proc.returncode if proc.returncode is not None else 1
        return (
            rc,
            stdout.decode("utf-8", errors="replace"),
            stderr.decode("utf-8", errors="replace"),
        )

    async def create(
        self,
        repo_path: Path,
        state_dir: Path,
        board: str,
        card: str,
        run_id: str,
        base_branch: str | None = None,
        *,
        run_dir: Path | None = None,
        change: str | None = None,
    ) -> WorktreeInfo:
        """Create `<state_dir>/worktrees/<board>-<card>-<run_id>` on a new branch."""
        safe_board = _safe_part(board, "board")
        safe_card = _safe_part(card, "card")
        safe_run = _safe_part(run_id, "run")
        branch = _branch_name(safe_board, safe_card, safe_run, change)
        repo = repo_path.resolve()
        worktrees_dir = state_dir / "worktrees"
        worktree_path = worktrees_dir / f"{safe_board}-{safe_card}-{safe_run}"
        base = base_branch or "HEAD"
        try:
            os.makedirs(state_dir, mode=0o700, exist_ok=True)
            private_dirs(state_dir, worktrees_dir)
        except OSError as error:
            reason = error.strerror or str(error)
            raise StartFailed(
                hide_tokens(f"cannot create worktrees folder: {reason}")[:200]
            ) from None
        async with self._lock_for(repo):
            rc_base, out_base, _ = await self._run_git(
                "-C", str(repo), "rev-parse", "--verify", f"{base}^{{commit}}"
            )
            base_commit = (
                out_base.strip() if rc_base == 0 and out_base.strip() else None
            )
            rc, _out, err = await self._run_git(
                "-C",
                str(repo),
                "worktree",
                "add",
                "-b",
                branch,
                str(worktree_path),
                base,
            )
            if rc != 0:
                detail = err.strip().splitlines()[-1] if err.strip() else f"exit {rc}"
                raise StartFailed(
                    hide_tokens(f"git worktree add failed: {detail}")[:200]
                )
        info = WorktreeInfo(
            repo=repo,
            worktree=worktree_path,
            branch=branch,
            base_commit=base_commit,
        )
        if run_dir is not None:
            try:
                _write_worktree_json(run_dir, info)
            except OSError as error:
                await self.abort(info)
                reason = error.strerror or str(error)
                raise StartFailed(
                    hide_tokens(f"cannot write worktree.json: {reason}")[:200]
                ) from None
        return info

    async def diff_summary(self, info: WorktreeInfo) -> str | None:
        """Summarize branch, commits, diff stat and uncommitted files; never raises."""
        if not info.worktree.is_dir():
            return None
        try:
            if info.base_commit is not None:
                rc_cnt, out_cnt, _ = await self._run_git(
                    "-C",
                    str(info.worktree),
                    "rev-list",
                    "--count",
                    f"{info.base_commit}..HEAD",
                )
                if rc_cnt != 0:
                    return None
                try:
                    count = int(out_cnt.strip())
                except ValueError:
                    return None
                diff_stat = ""
                if count > 0:
                    rc_diff, out_diff, _ = await self._run_git(
                        "-C",
                        str(info.worktree),
                        "diff",
                        "--stat",
                        f"{info.base_commit}..HEAD",
                    )
                    if rc_diff == 0 and out_diff.strip():
                        diff_stat = out_diff.strip("\r\n")
                label = "commit" if count == 1 else "commits"
                header = f"Branch: {info.branch} ({count} {label})"
            else:
                rc_wt, out_wt, _ = await self._run_git(
                    "-C", str(info.worktree), "rev-parse", "--is-inside-work-tree"
                )
                if rc_wt != 0 or out_wt.strip() != "true":
                    return None
                header = f"Branch: {info.branch}"
                diff_stat = ""

            rc_st, out_st, _ = await self._run_git(
                "-C", str(info.worktree), "status", "--short"
            )
            if rc_st != 0:
                return None
            uncommitted = out_st.strip("\r\n") if out_st.strip() else ""
        except StartFailed, OSError:
            return None

        parts = [header]
        if diff_stat:
            parts.append(diff_stat)
        if uncommitted:
            parts.append(f"Uncommitted:\n{uncommitted}")
        summary = "\n".join(parts)
        if len(summary) > _MAX_DIFF_SUMMARY_CHARS:
            summary = summary[: _MAX_DIFF_SUMMARY_CHARS - 3].rstrip() + "..."
        return summary

    async def cleanup(
        self, info: WorktreeInfo, final_state: str | None, policy: str
    ) -> bool:
        """Clean up a run's worktree directory according to `policy`."""
        if policy == "never":
            return False
        async with self._lock_for(info.repo):
            if not info.worktree.exists():
                return False
            if policy == "on-done":
                if final_state != "done":
                    return False
                rc_status, out_status, _ = await self._run_git(
                    "-C", str(info.worktree), "status", "--porcelain"
                )
                if rc_status != 0 or out_status.strip():
                    return False
                rc_rm, _, _ = await self._run_git(
                    "-C", str(info.repo), "worktree", "remove", str(info.worktree)
                )
                return rc_rm == 0
            if policy == "always":
                await self._run_git(
                    "-C",
                    str(info.repo),
                    "worktree",
                    "remove",
                    "--force",
                    str(info.worktree),
                )
                if info.worktree.exists():
                    await asyncio.to_thread(shutil.rmtree, info.worktree, True)
                    await self._run_git("-C", str(info.repo), "worktree", "prune")
                if info.base_commit is not None:
                    rc_head, out_head, _ = await self._run_git(
                        "-C",
                        str(info.repo),
                        "rev-parse",
                        "--verify",
                        f"refs/heads/{info.branch}",
                    )
                    if rc_head == 0 and out_head.strip() == info.base_commit:
                        await self._run_git(
                            "-C", str(info.repo), "branch", "-d", info.branch
                        )
                return not info.worktree.exists()
        return False

    async def abort(self, info: WorktreeInfo) -> None:
        """Remove worktree and newly created branch after a spawn failure."""
        async with self._lock_for(info.repo):
            with contextlib.suppress(StartFailed):
                await self._run_git(
                    "-C",
                    str(info.repo),
                    "worktree",
                    "remove",
                    "--force",
                    str(info.worktree),
                )
            if info.worktree.exists():
                await asyncio.to_thread(shutil.rmtree, info.worktree, True)
                with contextlib.suppress(StartFailed):
                    await self._run_git("-C", str(info.repo), "worktree", "prune")
            with contextlib.suppress(StartFailed):
                await self._run_git("-C", str(info.repo), "branch", "-D", info.branch)
