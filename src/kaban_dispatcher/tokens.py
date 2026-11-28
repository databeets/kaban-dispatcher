"""Token files, and keeping token-shaped text out of everything written."""

import re
from pathlib import Path

TOKEN_FORM = re.compile(r"kaban_[0-9a-f]{64}")
TOKEN_SHAPED = re.compile(r"kaban_[0-9A-Fa-f]{64,}")
HIDDEN = "kaban_[hidden]"

# A token file holds 70 characters and at most one line break.
_MAX_TOKEN_FILE_BYTES = 80


class TokenFileError(Exception):
    """A token file that cannot be read or does not hold one token.

    The message never holds anything of the file's content.
    """


def holds_token(text: str) -> bool:
    """Whether the text contains `kaban_` followed by 64 hexadecimal characters."""
    return TOKEN_SHAPED.search(text) is not None


def hide_tokens(text: str) -> str:
    """Write every token-shaped text as `kaban_[hidden]`."""
    return TOKEN_SHAPED.sub(HIDDEN, text)


def parse_token(data: bytes) -> str | None:
    """The token a token file holds, or None when it holds anything else."""
    for ending in (b"\r\n", b"\n"):
        if data.endswith(ending):
            data = data[: -len(ending)]
            break
    try:
        text = data.decode("ascii")
    except UnicodeDecodeError:
        return None
    if TOKEN_FORM.fullmatch(text) is None:
        return None
    return text


def read_token_file(path: Path) -> str:
    """Read one token from a file, or raise `TokenFileError`."""
    try:
        with path.open("rb") as file:
            data = file.read(_MAX_TOKEN_FILE_BYTES + 1)
    except OSError as error:
        reason = error.strerror or type(error).__name__
        raise TokenFileError(f"cannot read {path}: {reason}") from None
    token = parse_token(data)
    if token is None:
        raise TokenFileError(
            f"{path} does not hold one token (kaban_ and 64 lowercase hexadecimal "
            "characters, then at most one line break)"
        )
    return token
