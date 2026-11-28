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
    path: Path,
    run_json: Mapping[str, Any],
    card_json: Mapping[str, Any],
    skill: bytes,
) -> None:
    """Make the folder (0700) with run.json, card.json, skill.md and output.log."""
    os.makedirs(path.parent, mode=0o700, exist_ok=True)
    os.mkdir(path, 0o700)
    os.chmod(path, 0o700)
    _write_private(path / "run.json", _json_bytes(run_json))
    _write_private(path / "card.json", _json_bytes(card_json))
    _write_private(path / "skill.md", skill)
    _write_private(path / "output.log", b"")
