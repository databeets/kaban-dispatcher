"""The README names every configuration key and every log event."""

import sys
from pathlib import Path
from typing import Any

from kaban_dispatcher.config import load_config, settings_json
from kaban_dispatcher.log import EVENTS
from tests.conftest import toml_text

README = (Path(__file__).parent.parent / "README.md").read_text()


def key_names(value: Any, skip: set[str]) -> set[str]:
    names: set[str] = set()
    if isinstance(value, dict):
        for name, item in value.items():
            if name not in skip:
                names.add(name)
            names |= key_names(item, skip)
    return names


def test_every_key_is_named(tmp_path: Path) -> None:
    (tmp_path / "skills").mkdir()
    profile = {
        "command": [sys.executable],
        "reporter": "agent:x",
        "reporter_token_ref": "env:R_TOKEN",
    }
    path = tmp_path / "dispatcher.toml"
    path.write_text(
        toml_text(
            {
                "actor": "d",
                "server": {"token_ref": "env:D_TOKEN"},
                "profiles": {"p": profile},
            }
        )
    )
    tok = "kaban_" + "a" * 64
    tok2 = "kaban_" + "b" * 64
    settings, _ = load_config(path, env={"D_TOKEN": tok, "R_TOKEN": tok2})
    names = key_names(settings_json(settings), skip={"p"})
    assert {
        "kill_grace",
        "reporter_token_file",
        "token_ref",
        "reporter_token_ref",
    } <= names
    for name in sorted(names):
        assert f"{name} = " in README or f"`{name}`" in README, name


def test_every_event_is_named() -> None:
    for event in EVENTS:
        assert f"`{event}`" in README, event
