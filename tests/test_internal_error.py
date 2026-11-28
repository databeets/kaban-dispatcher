"""An unexpected error stops the dispatcher like a signal, with exit status 1."""

import asyncio
import io
import json
from pathlib import Path

import pytest

from kaban_dispatcher import cli
from kaban_dispatcher.adapters.command import CommandAdapter
from kaban_dispatcher.config import load_config, prepare_state_dir
from kaban_dispatcher.dispatch import Dispatcher
from kaban_dispatcher.log import Log
from tests.conftest import Folder, group_alive
from tests.fake_kaban import FakeKaban


def test_an_error_in_a_sweep(
    build: FakeKaban, folder: Folder, monkeypatch: pytest.MonkeyPatch
) -> None:
    card = build.card_in("build", "work")
    original = Dispatcher.sweep

    async def failing(self: Dispatcher, trigger: str, boards: set[str] | None) -> None:
        if any(held.handle is not None for held in self.held.values()):
            raise RuntimeError("injected into a sweep")
        await original(self, trigger, boards)

    monkeypatch.setattr(Dispatcher, "sweep", failing)
    settings, secrets = load_config(folder.config())
    prepare_state_dir(settings)
    stream = io.StringIO()
    log = Log(stream)
    adapter = CommandAdapter(log, settings.config_dir)
    status = asyncio.run(
        asyncio.wait_for(cli._main(settings, secrets, log, adapter, False), 20)
    )
    assert status == 1
    lines = [json.loads(line) for line in stream.getvalue().splitlines()]
    (stopping,) = [line for line in lines if line["event"] == "dispatcher.stopping"]
    assert (stopping["reason"], stopping["level"]) == ("internal-error", "error")
    assert "injected" in stopping["message"]
    run = build.runs("build", card)[0]
    assert run["state"] == "failed" and "stopped" in run["note"]
    start = folder.standin.start_of(card)
    assert start is not None and not group_alive(start["pgid"])
    assert Path(start["env"]["KABAN_RUN_DIR"]).is_dir()
