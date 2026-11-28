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
    profile = {"command": [sys.executable], "reporter": "agent:x"}
    path = tmp_path / "dispatcher.toml"
    path.write_text(toml_text({"actor": "d", "profiles": {"p": profile}}))
    settings, _ = load_config(path)
    names = key_names(settings_json(settings), skip={"p"})
    assert "kill_grace" in names and "reporter_token_file" in names
    for name in sorted(names):
        assert f"{name} = " in README or f"`{name}`" in README, name


def test_every_event_is_named() -> None:
    for event in EVENTS:
        assert f"`{event}`" in README, event
