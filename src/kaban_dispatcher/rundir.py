"""The run folder: where a run's files live, private to the dispatcher's user."""

import json
import os
import re
from collections.abc import Mapping
from pathlib import Path
from typing import Any

_PART = re.compile(r"[A-Za-z0-9_-][A-Za-z0-9._-]*")


def _part(text: str) -> str:
    if _PART.fullmatch(text) is None or ".." in text:
        raise OSError(f"{text!r} cannot be part of a folder name")
    return text


def run_dir_path(
    state_dir: Path, board: str, card: str, run: str, claimed: str
) -> Path:
    """`<state_dir>/runs/<board>/<card>/<run>-<claimed>` with `-` and `:` dropped."""
    stamp = claimed.replace("-", "").replace(":", "")
    return state_dir / "runs" / _part(board) / _part(card) / _part(f"{run}-{stamp}")


def process_record_path(state_dir: Path, board: str, card: str, run: str) -> Path:
    """`<state_dir>/processes/<board>-<card>-<run>.json`: only the dispatcher's."""
    name = f"{_part(board)}-{_part(card)}-{_part(run)}.json"
    return state_dir / "processes" / name


def private_dirs(root: Path, path: Path) -> None:
    """Make `path` and every missing folder between `root` and it, each mode 0700."""
    current = root
    for part in path.relative_to(root).parts:
        current = current / part
        try:
            os.mkdir(current, 0o700)
        except FileExistsError:
            continue
        os.chmod(current, 0o700)


def _write_private(path: Path, data: bytes) -> None:
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    try:
        os.fchmod(fd, 0o600)
        view = memoryview(data)
        while view:
            written = os.write(fd, view)
            view = view[written:]
    finally:
        os.close(fd)


def _json_bytes(value: Mapping[str, Any]) -> bytes:
    return (json.dumps(value, ensure_ascii=False, indent=2) + "\n").encode("utf-8")


def create_run_dir(
    state_dir: Path,
    path: Path,
    run_json: Mapping[str, Any],
    card_json: Mapping[str, Any],
    skill: bytes,
) -> None:
    """Make the folder with run.json, card.json, skill.md and output.log.

    Every folder made on the way under `state_dir` gets mode 0700.
    """
    private_dirs(state_dir, path.parent)
    os.mkdir(path, 0o700)
    os.chmod(path, 0o700)
    _write_private(path / "run.json", _json_bytes(run_json))
    _write_private(path / "card.json", _json_bytes(card_json))
    _write_private(path / "skill.md", skill)
    _write_private(path / "output.log", b"")
