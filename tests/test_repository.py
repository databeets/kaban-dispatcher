"""The repository holds no absolute local path, no token and no raw control text."""

import re
import subprocess
from pathlib import Path

ROOT = Path(__file__).parent.parent
# A home folder path: the folder names followed by a user's folder.
HOME_PATHS = re.compile("/(?:" + "Users|home" + ")/[A-Za-z0-9._-]")
TOKEN = re.compile("kaban_" + "[0-9a-f]{64}")
# The made-up token of the specs' scenarios, which no server ever issued.
EXAMPLE = "kaban_" + "0123456789abcdef" * 4
# Control characters other than tab and line feed (C0 and C1), line and paragraph
# separators, and direction marks.
RAW = re.compile(
    "["
    + "".join(chr(code) for code in (*range(0x00, 0x09), *range(0x0B, 0x20), 0x7F))
    + "".join(chr(code) for code in (0x200E, 0x200F, *range(0x202A, 0x202F)))
    + "".join(chr(code) for code in range(0x2066, 0x206A))
    + "".join(chr(code) for code in (*range(0x80, 0xA0), 0x2028, 0x2029))
    + "]"
)


def repository_files() -> list[Path]:
    listed = subprocess.run(
        ["git", "ls-files", "--cached", "--others", "--exclude-standard"],
        cwd=ROOT,
        capture_output=True,
        text=True,
        check=True,
    ).stdout.splitlines()
    return [ROOT / name for name in listed if (ROOT / name).is_file()]


def test_no_local_paths_tokens_or_raw_control_characters() -> None:
    files = repository_files()
    assert any(path.name == "pyproject.toml" for path in files)
    for path in files:
        text = path.read_bytes().decode("utf-8", "replace")
        assert not HOME_PATHS.search(text), path
        tokens = {found for found in TOKEN.findall(text) if found != EXAMPLE}
        assert not tokens, path
        assert not RAW.search(text), path
