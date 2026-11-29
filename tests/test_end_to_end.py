"""Optional: one card from claim to the `done` move against a real Kaban server.

Runs only when `KABAN_SERVER_CMD` names the server's start command (for example the
command a sibling checkout documents); it is started with `KABAN_PORT`,
`KABAN_DATA_DIR` and, for identity on, `KABAN_TOKENS_FILE`. Skipped otherwise.
"""

import http.client
import json
import os
import shlex
import subprocess
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

from tests.conftest import Folder, wait_for
from tests.fake_kaban import W, workflow_w
from tests.test_antigravity_adapter import write_fake_agy
from tests.test_claude_adapter import write_fake_claude
from tests.test_cli import free_port
from tests.test_worktree import git, init_repo

COMMAND = os.environ.get("KABAN_SERVER_CMD")
pytestmark = pytest.mark.skipif(not COMMAND, reason="KABAN_SERVER_CMD is not set")


class RealServer:
    """A real Kaban server process; looks enough like the stand-in for `Folder`."""

    def __init__(self, folder: Path, identity: bool) -> None:
        assert COMMAND is not None
        self.port = free_port()
        self.url = f"http://127.0.0.1:{self.port}"
        data = folder / "data"
        data.mkdir(parents=True)
        self.env = {k: v for k, v in os.environ.items() if not k.startswith("KABAN_")}
        self.env.update(KABAN_PORT=str(self.port), KABAN_DATA_DIR=str(data))
        self.tokens: dict[str, str] = {}
        if identity:
            self.env["KABAN_TOKENS_FILE"] = str(folder / "tokens.json")
            for actor in (
                "owner",
                "dispatcher",
                "agent:stand-in",
                "agent:claude",
                "agent:antigravity",
            ):
                done = subprocess.run(
                    [*shlex.split(COMMAND), "token", "add", actor],
                    env=self.env,
                    capture_output=True,
                    text=True,
                    timeout=60,
                    check=True,
                )
                self.tokens[actor] = done.stdout.strip()
        self.proc = subprocess.Popen(
            shlex.split(COMMAND),
            env=self.env,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        wait_for(self._answers, timeout=30)

    def _answers(self) -> bool:
        try:
            self.request("GET", "/api/v1/boards")
        except OSError:
            return False
        return True

    def request(
        self, method: str, path: str, body: dict[str, Any] | None = None
    ) -> Any:
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        headers = {"Content-Type": "application/json"}
        if method != "GET" and "owner" in self.tokens:
            headers["Authorization"] = f"Bearer {self.tokens['owner']}"
        data = None if body is None else json.dumps(body).encode()
        conn.request(method, path, body=data, headers=headers)
        answer = conn.getresponse()
        return json.loads(answer.read() or b"null")

    def stop(self) -> None:
        self.proc.terminate()
        try:
            self.proc.wait(timeout=10)
        except subprocess.TimeoutExpired:
            self.proc.kill()
            self.proc.wait(timeout=5)


@pytest.fixture(params=[False, True], ids=["identity-off", "identity-on"])
def real(request: pytest.FixtureRequest, tmp_path: Path) -> Iterator[RealServer]:
    server = RealServer(tmp_path / "server", identity=request.param)
    yield server
    server.stop()


def test_one_card_from_claim_to_the_done_move(real: RealServer, tmp_path: Path) -> None:
    real.request(
        "POST",
        "/api/v1/boards",
        {"key": "build", "name": "Build", "actor": "owner", "workflow": W},
    )
    folder = Folder(tmp_path / "F", real)
    server: dict[str, Any] = {"url": real.url}
    profile: dict[str, Any] = {}
    if real.tokens:
        (folder.path / "d.token").write_text(real.tokens["dispatcher"])
        (folder.path / "a.token").write_text(real.tokens["agent:stand-in"])
        server["token_file"] = "d.token"
        profile["reporter_token_file"] = "a.token"
    folder.config(plan="report:done:Done.;exit:0", server=server, profile=profile)
    program = folder.run()
    try:
        program.wait_line("sweep.finished", timeout=10)
        card = real.request(
            "POST", "/api/v1/boards/build/cards", {"title": "A", "actor": "owner"}
        )
        path = f"/api/v1/boards/build/cards/{card['id']}"
        real.request("POST", f"{path}/move", {"lane": "work", "actor": "owner"})
        wait_for(lambda: real.request("GET", path)["lane"] == "review", timeout=10)
        run = real.request("GET", f"{path}/runs/r1")
        assert (run["state"], run["ended_by"], run["note"]) == (
            "done",
            "agent:stand-in",
            "Done.",
        )
    finally:
        folder.stop_all()


def test_claude_adapter_with_worktree_and_cost(
    real: RealServer, tmp_path: Path
) -> None:
    real.request(
        "POST",
        "/api/v1/boards",
        {
            "key": "build",
            "name": "Build",
            "actor": "owner",
            "workflow": workflow_w(lane_work={"runner": "claude-dev"}),
        },
    )
    folder = Folder(tmp_path / "F", real)
    repo = init_repo(folder.path / "repos" / "demo")
    fake = write_fake_claude(folder.path)
    server: dict[str, Any] = {"url": real.url}
    claude_profile: dict[str, Any] = {
        "adapter": "claude",
        "command": [str(fake)],
        "reporter": "agent:claude",
        "repos": {"org/demo": str(repo)},
        "worktree": True,
        "cleanup_worktree": "on-done",
        "max_budget_usd": 2.0,
        "env": {
            "FAKE_CLAUDE_STDERR": "WARN: real server e2e stderr",
            "FAKE_CLAUDE_COMMIT": "e2e.txt",
            "FAKE_CLAUDE_COST": "0.123",
            "FAKE_CLAUDE_RESULT": "Committed e2e change cleanly.",
        },
    }
    if real.tokens:
        (folder.path / "d.token").write_text(real.tokens["dispatcher"])
        (folder.path / "c.token").write_text(real.tokens["agent:claude"])
        server["token_file"] = "d.token"
        claude_profile["reporter_token_file"] = "c.token"
    folder.config(server=server, profiles={"claude-dev": claude_profile})
    program = folder.run()
    try:
        program.wait_line("sweep.finished", timeout=10)
        card = real.request(
            "POST",
            "/api/v1/boards/build/cards",
            {
                "title": "Claude E2E",
                "actor": "owner",
                "repo": "org/demo",
                "change": "e2e-change",
            },
        )
        card_id = card["id"]
        path = f"/api/v1/boards/build/cards/{card_id}"
        real.request("POST", f"{path}/move", {"lane": "work", "actor": "owner"})
        wait_for(lambda: real.request("GET", path)["lane"] == "review", timeout=15)
        run = real.request("GET", f"{path}/runs/r1")
        assert run["state"] == "done"
        assert run["ended_by"] == "dispatcher"
        assert run["cost_usd"] == 0.123
        branch = f"kaban/build/{card_id}/e2e-change-r1"
        assert run["note"].startswith("Committed e2e change cleanly.\n\nBranch: ")
        assert f"{branch} (1 commit)" in run["note"]
        assert "e2e.txt" in run["note"]
        worktree_dir = folder.path / "state" / "worktrees" / f"build-{card_id}-r1"
        assert not worktree_dir.exists()
        assert git(repo, "branch", "--list", branch) != ""
        assert git(repo, "show", f"{branch}:e2e.txt") == f"by {card_id}"
    finally:
        folder.stop_all()


def test_antigravity_adapter_with_worktree(real: RealServer, tmp_path: Path) -> None:
    real.request(
        "POST",
        "/api/v1/boards",
        {
            "key": "build",
            "name": "Build",
            "actor": "owner",
            "workflow": workflow_w(lane_work={"runner": "agy-dev"}),
        },
    )
    folder = Folder(tmp_path / "F", real)
    repo = init_repo(folder.path / "repos" / "demo")
    fake = write_fake_agy(folder.path)
    server: dict[str, Any] = {"url": real.url}
    agy_profile: dict[str, Any] = {
        "adapter": "antigravity",
        "command": [str(fake)],
        "reporter": "agent:antigravity",
        "mode": "auto",
        "repos": {"org/demo": str(repo)},
        "worktree": True,
        "cleanup_worktree": "on-done",
        "env": {
            "FAKE_AGY_STDERR": "WARN: real server e2e stderr",
            "FAKE_AGY_COMMIT": "agy-e2e.txt",
            "FAKE_AGY_RESPONSE": "Committed antigravity e2e change cleanly.",
        },
    }
    if real.tokens:
        (folder.path / "d.token").write_text(real.tokens["dispatcher"])
        (folder.path / "a.token").write_text(real.tokens["agent:antigravity"])
        server["token_file"] = "d.token"
        agy_profile["reporter_token_file"] = "a.token"
    folder.config(server=server, profiles={"agy-dev": agy_profile})
    program = folder.run()
    try:
        program.wait_line("sweep.finished", timeout=10)
        card = real.request(
            "POST",
            "/api/v1/boards/build/cards",
            {
                "title": "Antigravity E2E",
                "actor": "owner",
                "repo": "org/demo",
                "change": "agy-e2e",
            },
        )
        card_id = card["id"]
        path = f"/api/v1/boards/build/cards/{card_id}"
        real.request("POST", f"{path}/move", {"lane": "work", "actor": "owner"})
        wait_for(lambda: real.request("GET", path)["lane"] == "review", timeout=15)
        run = real.request("GET", f"{path}/runs/r1")
        assert run["state"] == "done"
        assert run["ended_by"] == "dispatcher"
        branch = f"kaban/build/{card_id}/agy-e2e-r1"
        assert run["note"].startswith(
            "Committed antigravity e2e change cleanly.\n\nBranch: "
        )
        assert f"{branch} (1 commit)" in run["note"]
        assert "agy-e2e.txt" in run["note"]
        worktree_dir = folder.path / "state" / "worktrees" / f"build-{card_id}-r1"
        assert not worktree_dir.exists()
        assert git(repo, "branch", "--list", branch) != ""
        assert git(repo, "show", f"{branch}:agy-e2e.txt") == f"by {card_id}"
        runs_parent = folder.path / "state" / "runs" / "build" / card_id
        run_dir = next(runs_parent.iterdir())
        stream_events = [
            json.loads(line)["event"]
            for line in (run_dir / "antigravity-result.json").read_text().splitlines()
        ]
        assert stream_events == ["init", "step_update", "result"]
    finally:
        folder.stop_all()
