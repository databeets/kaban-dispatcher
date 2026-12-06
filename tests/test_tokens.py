"""Token files, secret references, and hiding token-shaped text."""

import subprocess
import sys
from pathlib import Path

import pytest

from kaban_dispatcher.tokens import (
    SecretRefError,
    TokenFileError,
    expand_user_path,
    hide_tokens,
    holds_token,
    parse_secret_ref,
    parse_token,
    read_token_file,
    resolve_secret_ref,
)
from tests.conftest import make_token


def test_hide_two_tokens() -> None:
    first, second = make_token(), make_token()
    text = f"a {first} b {second.upper().replace('KABAN_', 'kaban_')} c"
    assert hide_tokens(text) == "a kaban_[hidden] b kaban_[hidden] c"


def test_63_hexadecimal_characters_are_not_a_token() -> None:
    text = "kaban_" + "a" * 63
    assert hide_tokens(text) == text
    assert not holds_token(text)


def test_parse_token() -> None:
    token = make_token()
    assert parse_token(token.encode()) == token
    assert parse_token((token + "\n").encode()) == token
    assert parse_token((token + "\r\n").encode()) == token
    assert parse_token((token + "\n\n").encode()) is None
    assert parse_token(b" " + token.encode()) is None
    assert parse_token(b"kaban_secret-typo") is None


def test_read_token_file_never_echoes(tmp_path: Path) -> None:
    path = tmp_path / "t.token"
    path.write_text("kaban_secret-typo\n")
    with pytest.raises(TokenFileError) as caught:
        read_token_file(path)
    assert "secret-typo" not in str(caught.value)
    assert str(path) in str(caught.value)
    with pytest.raises(TokenFileError) as missing:
        read_token_file(tmp_path / "none.token")
    assert str(tmp_path / "none.token") in str(missing.value)


def test_expand_user_path(tmp_path: Path) -> None:
    fake_home = tmp_path / "h"
    assert expand_user_path("~", {"HOME": str(fake_home)}) == fake_home
    assert (
        expand_user_path(
            "~/.config/databeets/dispatcher.toml", {"HOME": str(fake_home)}
        )
        == fake_home / ".config" / "databeets" / "dispatcher.toml"
    )
    assert expand_user_path("relative/path.toml", {"HOME": str(fake_home)}) == Path(
        "relative/path.toml"
    )


@pytest.mark.parametrize(
    ("ref", "expected"),
    [
        (
            "keychain:databeets.kaban/dispatcher",
            ("keychain", "databeets.kaban/dispatcher"),
        ),
        (
            "keychain:com.example:kaban_1/agent/dev:1@host-name_2.0",
            ("keychain", "com.example:kaban_1/agent/dev:1@host-name_2.0"),
        ),
        ("file:~/.config/databeets/d.token", ("file", "~/.config/databeets/d.token")),
        ("env:KABAN_DISPATCHER_TOKEN", ("env", "KABAN_DISPATCHER_TOKEN")),
    ],
)
def test_parse_secret_ref_valid(ref: str, expected: tuple[str, str]) -> None:
    assert parse_secret_ref(ref) == expected


@pytest.mark.parametrize(
    "bad_ref",
    [
        "",
        "no-scheme",
        "vault:item",
        "keychain:",
        "keychain:service-only",
        "keychain:/account",
        "keychain:service/",
        "keychain:bad service/account",
        "keychain:service/bad account",
        "keychain:service/account\n",
        "file:",
        "file:bad\x00path",
        "env:",
        "env:1BAD",
        "env:BAD-VAR",
        "env:BAD VAR",
    ],
)
def test_parse_secret_ref_invalid(bad_ref: str) -> None:
    with pytest.raises(SecretRefError):
        parse_secret_ref(bad_ref)


def test_resolve_secret_ref_file(tmp_path: Path) -> None:
    token = make_token()
    fake_home = tmp_path / "home"
    (fake_home / "secrets").mkdir(parents=True)
    home_file = fake_home / "secrets" / "d.token"
    home_file.write_text(token + "\n")
    rel_file = tmp_path / "cfg" / "r.token"
    rel_file.parent.mkdir()
    rel_file.write_text(token)

    assert (
        resolve_secret_ref(
            "file:~/secrets/d.token",
            base=rel_file.parent,
            env={"HOME": str(fake_home)},
        )
        == token
    )
    assert resolve_secret_ref("file:r.token", base=rel_file.parent, env={}) == token

    rel_file.chmod(0o644)
    with pytest.raises(SecretRefError) as shared:
        resolve_secret_ref("file:r.token", base=rel_file.parent, env={})
    assert "group or others" in str(shared.value)


def test_resolve_secret_ref_env() -> None:
    token = make_token()
    assert resolve_secret_ref("env:MY_TOK", env={"MY_TOK": token}) == token

    with pytest.raises(SecretRefError) as missing:
        resolve_secret_ref("env:MY_TOK", env={})
    assert "MY_TOK" in str(missing.value)

    with pytest.raises(SecretRefError) as malformed:
        resolve_secret_ref("env:MY_TOK", env={"MY_TOK": "kaban_bad-secret"})
    assert "MY_TOK" in str(malformed.value)
    assert "bad-secret" not in str(malformed.value)


def test_resolve_secret_ref_keychain_mocked(monkeypatch: pytest.MonkeyPatch) -> None:
    token = make_token()
    calls: list[list[str]] = []

    def fake_run(
        cmd: list[str], **_kwargs: object
    ) -> subprocess.CompletedProcess[bytes]:
        calls.append(cmd)
        return subprocess.CompletedProcess(
            cmd, 0, stdout=(token + "\n").encode(), stderr=b""
        )

    monkeypatch.setattr(sys, "platform", "darwin")
    monkeypatch.setattr(subprocess, "run", fake_run)
    assert resolve_secret_ref("keychain:databeets.kaban/agent/dev:1@local") == token
    assert calls == [
        [
            "/usr/bin/security",
            "find-generic-password",
            "-s",
            "databeets.kaban",
            "-a",
            "agent/dev:1@local",
            "-w",
        ]
    ]


def test_resolve_secret_ref_keychain_errors(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(sys, "platform", "darwin")

    def not_found(
        cmd: list[str], **_kwargs: object
    ) -> subprocess.CompletedProcess[bytes]:
        return subprocess.CompletedProcess(cmd, 44, stdout=b"", stderr=b"not found")

    monkeypatch.setattr(subprocess, "run", not_found)
    with pytest.raises(SecretRefError) as caught:
        resolve_secret_ref("keychain:svc/acct")
    assert "not found" in str(caught.value)

    def bad_secret(
        cmd: list[str], **_kwargs: object
    ) -> subprocess.CompletedProcess[bytes]:
        return subprocess.CompletedProcess(
            cmd, 0, stdout=b"kaban_secret-leak\n", stderr=b""
        )

    monkeypatch.setattr(subprocess, "run", bad_secret)
    with pytest.raises(SecretRefError) as invalid:
        resolve_secret_ref("keychain:svc/acct")
    assert "secret-leak" not in str(invalid.value)

    def timed_out(
        cmd: list[str], **_kwargs: object
    ) -> subprocess.CompletedProcess[bytes]:
        raise subprocess.TimeoutExpired(cmd, 10)

    monkeypatch.setattr(subprocess, "run", timed_out)
    with pytest.raises(SecretRefError) as timeout_err:
        resolve_secret_ref("keychain:svc/acct")
    assert "timed out" in str(timeout_err.value)

    monkeypatch.setattr(sys, "platform", "linux")
    with pytest.raises(SecretRefError) as non_mac:
        resolve_secret_ref("keychain:svc/acct")
    assert (
        str(non_mac.value)
        == "keychain: token_ref is only supported on macOS; use file: or env: instead"
    )
