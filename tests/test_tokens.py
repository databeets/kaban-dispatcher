"""Token files and hiding token-shaped text."""

from pathlib import Path

import pytest

from kaban_dispatcher.tokens import (
    TokenFileError,
    hide_tokens,
    holds_token,
    parse_token,
    read_token_file,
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
