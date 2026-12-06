"""Token files, and keeping token-shaped text out of everything written."""

import os
import re
import stat
import subprocess
import sys
from collections.abc import Mapping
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
_KEYCHAIN_SERVICE = re.compile(r"[A-Za-z0-9._:-]+")
_KEYCHAIN_ACCOUNT = re.compile(r"[A-Za-z0-9._:@/-]+")
_ENV_VAR = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")
_KEYCHAIN_TIMEOUT_SECONDS = 10


class SecretRefError(Exception):
    """A secret reference that is invalid or cannot be resolved to one token.

    The message never holds anything of the resolved secret's content.
    """


def expand_user_path(raw: str, env: Mapping[str, str] | None = None) -> Path:
    """Expand a leading `~` (using `env['HOME']` when given) to a `Path`."""
    environ = os.environ if env is None else env
    if raw == "~":
        home = environ.get("HOME")
        if home:
            return Path(home)
    elif raw.startswith("~/"):
        home = environ.get("HOME")
        if home:
            return Path(home) / raw[2:]
    return Path(raw).expanduser()


def parse_secret_ref(ref: str) -> tuple[str, str]:
    """Validate secret-reference syntax and return `(scheme, target)`."""
    if not ref or "\x00" in ref:
        raise SecretRefError(
            "must be a secret reference (keychain:<service>/<account>, "
            "file:<path>, or env:<VAR>)"
        )
    scheme, sep, target = ref.partition(":")
    if not sep:
        raise SecretRefError("must start with keychain:, file:, or env:")
    if scheme == "keychain":
        service, slash, account = target.partition("/")
        if not slash or not service or not account:
            raise SecretRefError(
                "keychain reference must have the form keychain:<service>/<account>"
            )
        if _KEYCHAIN_SERVICE.fullmatch(service) is None:
            raise SecretRefError(
                "keychain service name may contain only [A-Za-z0-9._:-]"
            )
        if _KEYCHAIN_ACCOUNT.fullmatch(account) is None:
            raise SecretRefError(
                "keychain account name may contain only [A-Za-z0-9._:@/-]"
            )
        return scheme, target
    if scheme == "file":
        if not target or "\x00" in target:
            raise SecretRefError("file: reference must name a path")
        return scheme, target
    if scheme == "env":
        if _ENV_VAR.fullmatch(target) is None:
            raise SecretRefError(
                "env: reference must name a valid environment variable"
            )
        return scheme, target
    raise SecretRefError(
        f"unsupported secret reference scheme {scheme!r}; use keychain:, file:, or env:"
    )


def _read_keychain_token(service: str, account: str) -> str:
    if sys.platform != "darwin":
        raise SecretRefError(
            "keychain: token_ref is only supported on macOS; use file: or env: instead"
        )
    cmd = [
        "/usr/bin/security",
        "find-generic-password",
        "-s",
        service,
        "-a",
        account,
        "-w",
    ]
    try:
        proc = subprocess.run(
            cmd,
            capture_output=True,
            stdin=subprocess.DEVNULL,
            timeout=_KEYCHAIN_TIMEOUT_SECONDS,
        )
    except subprocess.TimeoutExpired:
        raise SecretRefError(
            f"keychain lookup timed out for {service}/{account}"
        ) from None
    except OSError as error:
        reason = error.strerror or type(error).__name__
        raise SecretRefError(
            f"cannot run /usr/bin/security for {service}/{account}: {reason}"
        ) from None
    if proc.returncode == 44:
        raise SecretRefError(
            f"keychain item not found for service {service} and account {account}"
        )
    if proc.returncode != 0:
        raise SecretRefError(
            f"keychain lookup failed for {service}/{account} "
            f"(exit status {proc.returncode})"
        )
    stdout = proc.stdout
    if isinstance(stdout, str):
        raw = stdout.encode("utf-8", errors="surrogateescape")
    elif stdout is None:
        raw = b""
    else:
        raw = stdout
    token = parse_token(raw)
    if token is None:
        raise SecretRefError(
            f"keychain item {service}/{account} does not hold one token "
            "(kaban_ and 64 lowercase hexadecimal characters)"
        )
    return token


def resolve_secret_ref(
    ref: str,
    *,
    base: Path | None = None,
    env: Mapping[str, str] | None = None,
) -> str:
    """Resolve `keychain:`, `file:`, or `env:` reference to one validated token."""
    scheme, target = parse_secret_ref(ref)
    environ = os.environ if env is None else env
    if scheme == "keychain":
        service, _, account = target.partition("/")
        return _read_keychain_token(service, account)
    if scheme == "file":
        resolved_base = Path.cwd() if base is None else base
        expanded = expand_user_path(target, environ)
        path = Path(os.path.abspath(resolved_base / expanded))
        try:
            return read_token_file(path)
        except TokenFileError as error:
            raise SecretRefError(str(error)) from None
    assert scheme == "env"
    if target not in environ:
        raise SecretRefError(f"environment variable {target} is not set")
    value = environ[target]
    if TOKEN_FORM.fullmatch(value) is None:
        raise SecretRefError(
            f"environment variable {target} does not hold one token "
            "(kaban_ and 64 lowercase hexadecimal characters)"
        )
    return value


def read_regular_file(path: Path, limit: int) -> tuple[bytes, int]:
    """Read at most `limit` bytes of a regular file and return `(bytes, st_mode)`."""
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NONBLOCK)
    except OSError as error:
        reason = error.strerror or type(error).__name__
        raise PrivateFileError("unreadable", f"cannot read {path}: {reason}") from None
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode):
            raise PrivateFileError("not-regular", f"{path} is not a regular file")
        chunks: list[bytes] = []
        size = 0
        while size <= limit:
            chunk = os.read(fd, limit + 1 - size)
            if not chunk:
                break
            chunks.append(chunk)
            size += len(chunk)
        return b"".join(chunks), info.st_mode
    except OSError as error:
        reason = error.strerror or type(error).__name__
        raise PrivateFileError("unreadable", f"cannot read {path}: {reason}") from None
    finally:
        os.close(fd)


def read_private_file(path: Path, limit: int) -> bytes:
    """Read at most `limit` bytes of a private regular file.

    The checks are made on the file that was opened, and the bytes are read from
    that same open file, so the file checked is the file read.
    """
    data, mode = read_regular_file(path, limit)
    if mode & _SHARED_BITS:
        raise PrivateFileError(
            "shared",
            f"{path} may be read or written by group or others; "
            "allow only its owner (chmod 600)",
        )
    return data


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
