"""The start: the started line, reaching the server, the identity check; tokens."""

import time
from collections.abc import Iterator
from pathlib import Path

import pytest

from tests.conftest import Folder, wait_for
from tests.fake_kaban import FakeKaban, Respond
from tests.test_cli import free_port
from tests.test_dispatch import quiet, started


class Tokens:
    def __init__(self) -> None:
        from tests.conftest import make_token

        self.dispatcher = make_token()
        self.other_dispatcher = make_token()
        self.agent = make_token()
        self.owner = make_token()


@pytest.fixture
def tokens() -> Tokens:
    return Tokens()


@pytest.fixture
def secure(tokens: Tokens) -> Iterator[FakeKaban]:
    server = FakeKaban(
        tokens={
            tokens.dispatcher: "dispatcher",
            tokens.other_dispatcher: "dispatcher-2",
            tokens.agent: "agent:stand-in",
            tokens.owner: "owner",
        }
    ).start()
    server.create_board("build")
    yield server
    server.stop()


def secure_folder(tmp_path: Path, kaban: FakeKaban) -> Folder:
    return Folder(tmp_path / "F", kaban)


def test_started_line_first(build: FakeKaban, folder: Folder) -> None:
    program = started(folder)
    lines = program.lines()
    first = lines[0]
    assert first["event"] == "dispatcher.started"
    assert (first["actor"], first["pid"]) == ("dispatcher", program.pid)
    assert first["version"] and first["settings"]["server"]["url"] == build.url
    events = [line["event"] for line in lines]
    assert events.index("stream.connected") < events.index("sweep.started")
    sweep = next(line for line in lines if line["event"] == "sweep.started")
    assert sweep["trigger"] == "start"


def test_nothing_listens(folder: Folder) -> None:
    folder.config(
        server={"url": f"http://127.0.0.1:{free_port()}"}, timing={"start_timeout": 1}
    )
    began = time.monotonic()
    program = folder.run()
    assert program.wait(timeout=1 + 2 + 2) == 4
    assert time.monotonic() - began < 1 + 2 + 2
    assert program.events("request.failed")
    assert program.lines()[-1]["event"] == "dispatcher.stopped"
    assert program.lines()[-1]["exit_status"] == 4


def test_the_server_comes_up_a_little_later(tmp_path: Path) -> None:
    kaban = FakeKaban()
    kaban.port = free_port()
    kaban.create_board("build")
    card = kaban.card_in("build", "work")
    folder = Folder(tmp_path / "F", kaban)
    try:
        folder.config(timing={"start_timeout": 10})
        program = folder.run()
        time.sleep(2)
        assert program.proc.poll() is None
        kaban.start()
        began = time.monotonic()
        wait_for(lambda: kaban.runs("build", card), timeout=5)
        assert time.monotonic() - began < 5
    finally:
        folder.stop_all()
        kaban.stop()


def test_not_a_kaban_server(kaban: FakeKaban, folder: Folder) -> None:
    kaban.hook = lambda request: Respond(200, b"<html>not kaban</html>")
    folder.config(timing={"start_timeout": 1})
    assert folder.run().wait(timeout=6) == 4


def test_a_server_without_the_identity_request(
    kaban: FakeKaban, folder: Folder
) -> None:
    kaban.whoami_missing = True
    folder.config(timing={"start_timeout": 1})
    program = folder.run()
    assert program.wait(timeout=6) == 4
    assert program.events("request.failed", path="/api/v1/whoami", status=404)


def test_identity_off_passes(build: FakeKaban, folder: Folder) -> None:
    program = started(folder)
    quiet(1.5)
    assert program.proc.poll() is None
    assert len(build.seen("GET", "/api/v1/whoami")) == 1
    assert build.seen("POST") == []


def test_a_token_the_server_does_not_know(secure: FakeKaban, tmp_path: Path) -> None:
    from tests.conftest import make_token

    folder = secure_folder(tmp_path, secure)
    unknown = make_token()
    (folder.path / "d.token").write_text(unknown)
    card = secure.card_in("build", "work")
    folder.config(server={"url": secure.url, "token_file": "d.token"})
    program = folder.run()
    began = time.monotonic()
    assert program.wait(timeout=5) == 5
    assert time.monotonic() - began < 3
    assert secure.runs("build", card) == []
    assert unknown not in program.err_path.read_text()
    assert unknown[6:] not in program.err_path.read_text()
    assert program.events("token.refused")


def test_no_token_while_identity_is_on(secure: FakeKaban, tmp_path: Path) -> None:
    folder = secure_folder(tmp_path, secure)
    folder.config()
    program = folder.run()
    assert program.wait(timeout=5) == 5
    (line,) = program.events("token.refused")
    assert "server.token_file" in line["message"]


def test_the_token_of_another_actor(
    secure: FakeKaban, tmp_path: Path, tokens: Tokens
) -> None:
    folder = secure_folder(tmp_path, secure)
    (folder.path / "d.token").write_text(tokens.other_dispatcher)
    card = secure.card_in("build", "work")
    folder.config(server={"url": secure.url, "token_file": "d.token"})
    program = folder.run()
    assert program.wait(timeout=5) == 3
    (line,) = program.events("config.invalid")
    assert line["key"] == "actor"
    assert "dispatcher-2" in line["message"] and "of dispatcher" in line["message"]
    assert secure.runs("build", card) == []


def test_tokens_on_writes_only_and_never_shown(
    secure: FakeKaban, tmp_path: Path, tokens: Tokens
) -> None:
    folder = secure_folder(tmp_path, secure)
    (folder.path / "d.token").write_text(tokens.dispatcher + "\n")
    (folder.path / "a.token").write_text(tokens.agent)
    folder.config(
        plan="report:done;exit:0",
        server={"url": secure.url, "token_file": "d.token"},
        profile={"reporter_token_file": "a.token"},
        log_file="dispatcher.log",
    )
    program = folder.run()
    try:
        program.wait_line("sweep.finished")
        card = secure.card_in("build", "work")
        wait_for(lambda: secure.card_lane("build", card) == "review", timeout=5)
        run = secure.runs("build", card)[0]
        assert run["ended_by"] == "agent:stand-in"
        start = folder.standin.start_of(card)
        assert start is not None
        assert start["env"]["KABAN_TOKEN"] == tokens.agent
        assert not [arg for arg in start["argv"] if tokens.agent in arg]
        run_dir = Path(start["env"]["KABAN_RUN_DIR"])
        for path in run_dir.iterdir():
            for token in (tokens.agent, tokens.dispatcher):
                assert token not in path.read_text(), path.name
        claims = 0
        for request in secure.requests:
            header = request.headers.get("authorization")
            body = request.body if isinstance(request.body, dict) else {}
            if request.path == "/api/v1/whoami":
                assert header == f"Bearer {tokens.dispatcher}"
            elif request.method == "GET":
                assert header is None, request.path
            elif body.get("actor") == "dispatcher":
                assert header == f"Bearer {tokens.dispatcher}", request.path
                claims += request.path.endswith("/runs")
            else:
                assert header == f"Bearer {tokens.agent}", request.path
        assert claims == 1
        program.signal()
        assert program.wait() == 0
    finally:
        folder.stop_all()
    for text in (
        program.err_path.read_text(),
        (folder.path / "dispatcher.log").read_text(),
    ):
        for token in (tokens.agent, tokens.dispatcher):
            assert token not in text and token[6:] not in text
    assert program.stdout() == ""


def test_notes_and_folder_are_clean(
    secure: FakeKaban, tmp_path: Path, tokens: Tokens
) -> None:
    folder = secure_folder(tmp_path, secure)
    (folder.path / "d.token").write_text(tokens.dispatcher)
    (folder.path / "a.token").write_text(tokens.agent)
    folder.config(
        plan="exit:3",
        server={"url": secure.url, "token_file": "d.token"},
        profile={"reporter_token_file": "a.token"},
    )
    program = folder.run()
    try:
        program.wait_line("sweep.finished")
        card = secure.card_in("build", "work")
        wait_for(lambda: secure.card_lane("build", card) == "broken", timeout=5)
        note = secure.runs("build", card)[0]["note"]
        start = folder.standin.start_of(card)
        assert start is not None
        run_dir = Path(start["env"]["KABAN_RUN_DIR"])
        texts = [note, program.stdout()]
        texts += [(run_dir / name).read_text() for name in ("run.json", "card.json")]
        texts.append((run_dir / "skill.md").read_text())
        for text in texts:
            assert tokens.agent not in text and tokens.dispatcher not in text
    finally:
        folder.stop_all()


def test_token_hidden_when_the_board_shows_one(
    kaban: FakeKaban, folder: Folder
) -> None:
    from tests.fake_kaban import workflow_w

    shaped = "kaban_" + "0123456789abcdef" * 4
    kaban.create_board("build", workflow_w(lane_work={"skill": shaped}))
    program = started(folder)
    card = kaban.card_in("build", "work")
    program.wait_line("card.skipped", card=card, reason="skill-missing")
    text = program.err_path.read_text()
    assert "0123456789abcdef0123456789abcdef" not in text
    assert "kaban_[hidden]" in text
