"""Token files, and keeping token-shaped text out of everything written."""

import os
import re
import stat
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


class PrivateFileError(Exception):
    """A file that cannot be read, is not a regular file, or is not private.

    `kind` is `unreadable`, `not-regular` or `shared`; the message names the path
    and never holds anything of the file's content.
    """

    def __init__(self, kind: str, message: str) -> None:
        super().__init__(message)
        self.kind = kind


_SHARED_BITS = 0o066  # read or write for group or others


def read_private_file(path: Path, limit: int) -> bytes:
    """Read at most `limit` bytes of a private regular file.

    The checks are made on the file that was opened, and the bytes are read from
    that same open file, so the file checked is the file read.
    """
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NONBLOCK)
    except OSError as error:
        reason = error.strerror or type(error).__name__
        raise PrivateFileError("unreadable", f"cannot read {path}: {reason}") from None
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode):
            raise PrivateFileError("not-regular", f"{path} is not a regular file")
        if info.st_mode & _SHARED_BITS:
            raise PrivateFileError(
                "shared",
                f"{path} may be read or written by group or others; "
                "allow only its owner (chmod 600)",
            )
        chunks: list[bytes] = []
        size = 0
        while size <= limit:
            chunk = os.read(fd, limit + 1 - size)
            if not chunk:
                break
            chunks.append(chunk)
            size += len(chunk)
        return b"".join(chunks)
    except OSError as error:
        reason = error.strerror or type(error).__name__
        raise PrivateFileError("unreadable", f"cannot read {path}: {reason}") from None
    finally:
        os.close(fd)


def read_token_file(path: Path) -> str:
    """Read one token from a private file, or raise `TokenFileError`."""
    not_a_token = TokenFileError(
        f"{path} does not hold one token (kaban_ and 64 lowercase hexadecimal "
        "characters, then at most one line break)"
    )
    try:
        data = read_private_file(path, _MAX_TOKEN_FILE_BYTES)
    except PrivateFileError as error:
        if error.kind == "not-regular":
            raise not_a_token from None  # a folder is refused like a wrong file
        raise TokenFileError(str(error)) from None
    token = parse_token(data)
    if token is None:
        raise not_a_token
    return token
