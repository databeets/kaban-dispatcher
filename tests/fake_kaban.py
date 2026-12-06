"""A stand-in Kaban server: the builder's own model of the API the dispatcher uses.

It holds boards, workflows, cards and runs in memory, follows the server's specs for
the requests the dispatcher makes (and the owner's requests a test needs), and has
switches to delay, drop or refuse chosen requests. It is not the Kaban server.
"""

import fnmatch
import json
import queue
import socket
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any
from urllib.parse import parse_qs, urlsplit

type JSON = dict[str, Any]

OPEN = ("claimed", "running")
OUTCOMES = ("done", "needs-input", "failed")

W: JSON = {
    "start": "todo",
    "lanes": [
        {"slug": "todo", "name": "To do", "kind": "queue"},
        {
            "slug": "work",
            "name": "Work",
            "kind": "agent",
            "skill": "do-work",
            "runner": "stand-in",
        },
        {
            "slug": "other",
            "name": "Other",
            "kind": "agent",
            "skill": "do-work",
            "runner": "elsewhere",
        },
        {"slug": "review", "name": "Review", "kind": "gate"},
        {"slug": "asked", "name": "Asked", "kind": "gate"},
        {"slug": "broken", "name": "Broken", "kind": "gate"},
        {"slug": "done", "name": "Done", "kind": "done"},
    ],
    "transitions": [{"from": "*", "to": "*", "by": ["owner", "dispatcher"]}],
    "actors": {"owner": ["owner"], "dispatcher": ["dispatcher", "dispatcher-2"]},
    "outcomes": {
        "work": {"done": "review", "needs-input": "asked", "failed": "broken"}
    },
}


def workflow_w(**changes: Any) -> JSON:
    """Workflow `W`, lanes changed by slug (`lane_work={"skill": None}`) or by key."""
    workflow: JSON = json.loads(json.dumps(W))
    for key, value in changes.items():
        if key.startswith("lane_"):
            slug = key.removeprefix("lane_")
            for lane in workflow["lanes"]:
                if lane["slug"] == slug:
                    lane.update(value)
        else:
            workflow[key] = value
    return workflow


def now() -> str:
    return datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


class Problem(Exception):
    def __init__(self, status: int, body: JSON) -> None:
        super().__init__(status)
        self.status = status
        self.body = body


def problem(status: int, error: str, **extra: Any) -> Problem:
    return Problem(status, {"error": error, **extra})


@dataclass
class Request:
    method: str
    path: str
    query: str
    headers: dict[str, str]
    body: Any
    at: float


@dataclass(frozen=True)
class Respond:
    """Answer this without handling it."""

    status: int
    body: Any


@dataclass(frozen=True)
class Delay:
    """Wait before handling."""

    seconds: float


@dataclass(frozen=True)
class HoldAnswer:
    """Handle, then wait before answering."""

    seconds: float


@dataclass(frozen=True)
class DropAnswer:
    """Handle, then close the connection without answering."""


type Action = Respond | Delay | HoldAnswer | DropAnswer


@dataclass
class Board:
    key: str
    name: str
    created: str
    workflow: JSON
    cards: dict[str, JSON] = field(default_factory=dict)


def full_workflow(definition: JSON) -> JSON:
    lanes: list[JSON] = []
    for lane in definition["lanes"]:
        entry: JSON = {
            "slug": lane["slug"],
            "name": lane["name"],
            "kind": lane["kind"],
            "display": lane.get("display") or "column",
            "skill": lane.get("skill"),
            "runner": lane.get("runner"),
        }
        if "skills_by_type" in lane:
            entry["skills_by_type"] = json.loads(json.dumps(lane["skills_by_type"]))
        lanes.append(entry)
    actors = definition.get("actors") or {}
    outcomes: JSON = {}
    for slug, targets in (definition.get("outcomes") or {}).items():
        outcomes[slug] = {name: (targets or {}).get(name) for name in OUTCOMES}
    return {
        "start": definition["start"],
        "lanes": lanes,
        "transitions": definition["transitions"],
        "actors": {
            "owner": list(actors.get("owner") or []),
            "dispatcher": list(actors.get("dispatcher") or []),
        },
        "outcomes": outcomes,
    }


def _resolve_lane_skill_runner(
    lane: JSON, card_type: str | None
) -> tuple[str | None, str | None]:
    default_skill: str | None = lane.get("skill")
    default_runner: str | None = lane.get("runner")
    routes = lane.get("skills_by_type")
    if card_type is None or not isinstance(routes, dict):
        return default_skill, default_runner
    entries: list[tuple[str, str, str | None]] = []
    for pattern, target in routes.items():
        if isinstance(target, str):
            entries.append((pattern, target, None))
        elif isinstance(target, dict):
            entries.append((pattern, target["skill"], target.get("runner")))
    for pattern, skill, runner in entries:
        if pattern == card_type:
            return skill, (runner if runner is not None else default_runner)
    for pattern, skill, runner in entries:
        if fnmatch.fnmatchcase(card_type, pattern):
            return skill, (runner if runner is not None else default_runner)
    return default_skill, default_runner


class FakeKaban:
    def __init__(
        self, tokens: dict[str, str] | None = None, ping_interval: float = 1.0
    ):
        self.tokens = tokens  # token -> actor; None means identity off
        self.ping_interval = ping_interval
        self.lock = threading.RLock()
        self.boards: dict[str, Board] = {}
        self.next_number = 1
        self.next_event = 1
        self.events: list[JSON] = []
        self.subscribers: list[queue.Queue[JSON]] = []
        self.requests: list[Request] = []
        self.hook: Callable[[Request], Action | None] | None = None
        self.whoami_missing = False
        self.stream_silent = False
        self.stream_generation = 0
        self.port = 0
        self._server: ThreadingHTTPServer | None = None

    # -- serving -------------------------------------------------------------

    @property
    def url(self) -> str:
        return f"http://127.0.0.1:{self.port}"

    def start(self) -> FakeKaban:
        handler = type("Handler", (_Handler,), {"kaban": self})
        server = ThreadingHTTPServer(("127.0.0.1", self.port), handler)
        server.daemon_threads = True
        self.port = server.server_address[1]
        self._server = server
        threading.Thread(
            target=server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True
        ).start()
        return self

    def stop(self) -> None:
        if self._server is not None:
            self.close_streams()
            self._server.shutdown()
            self._server.server_close()
            self._server = None

    def close_streams(self) -> None:
        with self.lock:
            self.stream_generation += 1

    # -- recorded requests ---------------------------------------------------

    def seen(self, method: str | None = None, path: str | None = None) -> list[Request]:
        with self.lock:
            return [
                request
                for request in self.requests
                if (method is None or request.method == method)
                and (path is None or request.path == path)
            ]

    def claims(self, board: str, card: str) -> list[Request]:
        return self.seen("POST", f"/api/v1/boards/{board}/cards/{card}/runs")

    # -- events --------------------------------------------------------------

    def emit(self, event: JSON) -> None:
        event = {
            "id": f"{self.next_event:012d}",
            "at": now(),
            "source": "board",
            **event,
        }
        self.next_event += 1
        self.events.append(event)
        for subscriber in self.subscribers:
            subscriber.put(event)

    def run_events(self, card: str, run: str) -> list[JSON]:
        with self.lock:
            return [
                event
                for event in self.events
                if event["kind"] == "run.changed"
                and event["card"] == card
                and event["run"] == run
            ]

    # -- the model -----------------------------------------------------------

    def kind_of(self, board: Board, actor: str) -> str:
        actors = board.workflow["actors"]
        if actor in actors["owner"]:
            return "owner"
        if actor in actors["dispatcher"]:
            return "dispatcher"
        return "agent"

    def board(self, key: str) -> Board:
        board = self.boards.get(key)
        if board is None:
            raise problem(404, f"no board {key}")
        return board

    def card_state(self, key: str, card: str) -> tuple[Board, JSON]:
        board = self.board(key)
        state = board.cards.get(card)
        if state is None:
            raise problem(404, f"no card {card}")
        return board, state

    def lane_kind(self, board: Board, slug: str) -> str | None:
        for lane in board.workflow["lanes"]:
            if lane["slug"] == slug:
                kind: str = lane["kind"]
                return kind
        return None

    def visit_run(self, state: JSON) -> JSON | None:
        for run in state["runs"]:
            if run["lane_revision"] == state["lane_revision"]:
                found: JSON = run
                return found
        return None

    @staticmethod
    def summary(run: JSON | None) -> JSON | None:
        if run is None:
            return None
        keys = ("id", "state", "runner", "claimed_by", "claimed", "started", "ended")
        return {key: run[key] for key in keys}

    def card_json(self, state: JSON, *, body: bool) -> JSON:
        card = {
            key: value for key, value in state.items() if key not in ("runs", "body")
        }
        card["comment_count"] = 0
        card["open_questions"] = []
        card["run"] = self.summary(self.visit_run(state))
        if body:
            card["body"] = state["body"]
        return card

    def create_board(
        self, key: str, workflow: JSON | None = None, actor: str = "owner"
    ) -> JSON:
        with self.lock:
            if key in self.boards:
                raise problem(409, f"board {key} exists")
            definition = workflow if workflow is not None else W
            board = Board(key, key.title(), now(), full_workflow(definition))
            self.boards[key] = board
            return {"key": key, "name": board.name, "created": board.created}

    def replace_workflow(self, key: str, workflow: JSON, actor: str = "owner") -> JSON:
        with self.lock:
            board = self.board(key)
            if self.kind_of(board, actor) != "owner":
                raise problem(403, "only an owner replaces a workflow")
            new = full_workflow(workflow)
            if new != board.workflow:
                board.workflow = new
                self.emit({"kind": "workflow.replaced", "board": key, "actor": actor})
            return new

    def delete_board(self, key: str, actor: str = "owner") -> JSON:
        with self.lock:
            board = self.board(key)
            busy = [
                card_id
                for card_id, state in board.cards.items()
                if (run := self.visit_run(state)) is not None and run["state"] in OPEN
            ]
            if busy:
                raise problem(409, f"agents at work on {busy}", cards=busy)
            del self.boards[key]
            self.emit({"kind": "board.deleted", "board": key, "actor": actor})
            return {"key": key}

    def create_card(
        self,
        key: str,
        title: str = "A card",
        actor: str = "owner",
        depends_on: list[str] | None = None,
        ai_budget_usd: float | None = None,
        body: str = "",
        repo: str | None = None,
        change: str | None = None,
        type: str | None = None,
        source: str | None = None,
    ) -> JSON:
        with self.lock:
            board = self.board(key)
            card_id = f"task-{self.next_number:04d}"
            self.next_number += 1
            stamp = now()
            state: JSON = {
                "id": card_id,
                "board": key,
                "title": title,
                "lane": board.workflow["start"],
                "type": type,
                "goal": None,
                "impact": None,
                "urgency": None,
                "source": source,
                "repo": repo,
                "change": change,
                "depends_on": list(depends_on or []),
                "ai_budget_usd": ai_budget_usd,
                "external_ref": None,
                "eta": None,
                "eta_status": None,
                "eta_note": None,
                "revision": 1,
                "lane_revision": 1,
                "previous_lane": None,
                "created": stamp,
                "updated": stamp,
                "body": body,
                "runs": [],
            }
            board.cards[card_id] = state
            lane = state["lane"]
            self.emit(
                {
                    "kind": "card.moved",
                    "board": key,
                    "card": card_id,
                    "lane": lane,
                    "from": None,
                    "revision": 1,
                    "key": f"{card_id}:{lane}:1",
                    "actor": actor,
                }
            )
            return self.card_json(state, body=True)

    def card_in(self, key: str, lane: str, **create: Any) -> str:
        """A card created on the board and moved to `lane` by the owner."""
        card: str = self.create_card(key, **create)["id"]
        self.move(key, card, lane)
        return card

    def move(
        self,
        key: str,
        card: str,
        lane: str,
        actor: str = "owner",
        revision: int | None = None,
        lane_revision: int | None = None,
    ) -> JSON:
        with self.lock:
            board, state = self.card_state(key, card)
            if self.lane_kind(board, lane) is None:
                raise problem(400, f"no lane {lane}")
            if revision is not None and revision != state["revision"]:
                raise problem(
                    409, "stale revision", card=self.card_json(state, body=True)
                )
            if lane_revision is not None and lane_revision != state["lane_revision"]:
                raise problem(
                    409, "stale lane revision", card=self.card_json(state, body=True)
                )
            if lane == state["lane"]:
                return self.card_json(state, body=False)
            kind = self.kind_of(board, actor)
            matching = [
                transition
                for transition in board.workflow["transitions"]
                if transition["from"] in ("*", state["lane"])
                and transition["to"] in ("*", lane)
            ]
            if not matching:
                raise problem(409, "no transition allows this move")
            if not any(kind in transition["by"] for transition in matching):
                raise problem(403, f"{actor} may not make this move")
            run = self.visit_run(state)
            if run is not None and run["state"] in OPEN:
                stamp = now()
                run.update(
                    state="failed", ended=stamp, end_reason="card-moved", ended_by=actor
                )
                self.emit_run(run, actor)
            previous = state["lane"]
            state["revision"] += 1
            state["lane_revision"] = state["revision"]
            state["previous_lane"] = previous
            state["lane"] = lane
            state["updated"] = now()
            self.emit(
                {
                    "kind": "card.moved",
                    "board": key,
                    "card": card,
                    "lane": lane,
                    "from": previous,
                    "revision": state["revision"],
                    "key": f"{card}:{lane}:{state['revision']}",
                    "actor": actor,
                }
            )
            return self.card_json(state, body=False)

    def edit(self, key: str, card: str, actor: str = "owner", **fields: Any) -> JSON:
        with self.lock:
            _board, state = self.card_state(key, card)
            changed = sorted(
                name for name, value in fields.items() if state[name] != value
            )
            if changed:
                state.update(fields)
                state["revision"] += 1
                state["updated"] = now()
                self.emit(
                    {
                        "kind": "card.updated",
                        "board": key,
                        "card": card,
                        "lane": state["lane"],
                        "revision": state["revision"],
                        "fields": changed,
                        "key": f"{card}:updated:{state['revision']}",
                        "actor": actor,
                    }
                )
            return self.card_json(state, body=True)

    def emit_run(self, run: JSON, actor: str) -> None:
        keys = (
            "board",
            "card",
            "lane",
            "lane_revision",
            "state",
            "skill",
            "runner",
            "claimed_by",
            "reporter",
            "end_reason",
            "cost_usd",
            "question",
        )
        event = {
            "kind": "run.changed",
            "run": run["id"],
            **{key: run[key] for key in keys},
        }
        event["key"] = f"{run['card']}:run:{run['id']}:{run['state']}"
        event["actor"] = actor
        self.emit(event)

    def claim(
        self,
        key: str,
        card: str,
        actor: str = "dispatcher",
        lane_revision: int | None = None,
        reporter: str | None = None,
    ) -> JSON:
        with self.lock:
            board, state = self.card_state(key, card)
            if self.kind_of(board, actor) != "dispatcher":
                raise problem(403, f"{actor} is not a dispatcher")
            lane = next(
                item
                for item in board.workflow["lanes"]
                if item["slug"] == state["lane"]
            )
            if lane["kind"] != "agent":
                raise problem(409, "not in an agent lane", reason="not-agent-lane")
            if lane_revision is None:
                lane_revision = state["lane_revision"]
            if lane_revision != state["lane_revision"]:
                raise problem(409, "another visit", reason="lane-revision")
            existing = self.visit_run(state)
            if existing is not None:
                raise problem(
                    409, "run exists", reason="run-exists", run=self.summary(existing)
                )
            for dependency in state["depends_on"]:
                other = board.cards.get(dependency)
                if other is None or self.lane_kind(board, other["lane"]) != "done":
                    raise problem(409, "blocked", reason="blocked")
            skill, runner = _resolve_lane_skill_runner(lane, state.get("type"))
            run: JSON = {
                "id": f"r{len(state['runs']) + 1}",
                "board": key,
                "card": card,
                "lane": state["lane"],
                "lane_revision": lane_revision,
                "state": "claimed",
                "skill": skill,
                "runner": runner,
                "claimed_by": actor,
                "reporter": reporter,
                "claimed": now(),
                "started": None,
                "ended": None,
                "end_reason": None,
                "ended_by": None,
                "cost_usd": None,
                "question": None,
                "note": None,
            }
            state["runs"].append(run)
            self.emit_run(run, actor)
            return dict(run)

    def find_run(self, key: str, card: str, run_id: str) -> tuple[Board, JSON, JSON]:
        board, state = self.card_state(key, card)
        for run in state["runs"]:
            if run["id"] == run_id:
                return board, state, run
        raise problem(404, f"no run {run_id}")

    def get_run(self, key: str, card: str, run_id: str) -> JSON:
        with self.lock:
            return dict(self.find_run(key, card, run_id)[2])

    def report(
        self,
        key: str,
        card: str,
        run_id: str,
        state_name: str,
        actor: str = "owner",
        note: str | None = None,
        cost_usd: float | None = None,
        question: str | None = None,
    ) -> JSON:
        with self.lock:
            board, _state, run = self.find_run(key, card, run_id)
            if state_name not in ("running", *OUTCOMES):
                raise problem(400, "unknown state")
            if state_name == "running" and (note is not None or cost_usd is not None):
                raise problem(400, "a running report takes no note or cost")
            allowed = actor in (run["claimed_by"], run["reporter"]) or (
                state_name == "failed"
                and self.kind_of(board, actor) in ("owner", "dispatcher")
            )
            if not allowed:
                raise problem(403, f"{actor} may not report on this run")
            if run["state"] not in OPEN:
                raise problem(409, "the run has ended", reason="run-ended")
            if state_name == "running":
                if run["state"] == "claimed":
                    run.update(state="running", started=now())
                    self.emit_run(run, actor)
                return dict(run)
            run.update(
                state=state_name,
                ended=now(),
                end_reason="reported",
                ended_by=actor,
                note=note,
                cost_usd=cost_usd,
                question=question,
            )
            self.emit_run(run, actor)
            return dict(run)

    def set_card_eta(
        self,
        key: str,
        card: str,
        actor: str = "dispatcher",
        eta: str | None = None,
        eta_status: str | None = None,
        eta_note: str | None = None,
    ) -> JSON:
        with self.lock:
            _board, state = self.card_state(key, card)
            state["eta"] = eta
            state["eta_status"] = eta_status
            state["eta_note"] = eta_note
            self.emit(
                {
                    "kind": "card.eta",
                    "board": key,
                    "card": card,
                    "eta": eta,
                    "eta_status": eta_status,
                    "eta_note": eta_note,
                    "actor": actor,
                }
            )
            return self.card_json(state, body=False)

    def card_lane(self, key: str, card: str) -> str:
        with self.lock:
            lane: str = self.card_state(key, card)[1]["lane"]
            return lane

    def runs(self, key: str, card: str) -> list[JSON]:
        with self.lock:
            return [dict(run) for run in self.card_state(key, card)[1]["runs"]]

    # -- HTTP routing --------------------------------------------------------

    def actor_of(self, request: Request) -> tuple[str | None, bool]:
        """The token's actor (identity on) and whether the token is valid."""
        if self.tokens is None:
            return None, True
        header = request.headers.get("authorization", "")
        scheme, _, token = header.partition(" ")
        if scheme.lower() != "bearer" or token.strip() not in self.tokens:
            return None, False
        return self.tokens[token.strip()], True

    def route(self, request: Request) -> tuple[int, Any]:
        parts = [part for part in request.path.split("/") if part][2:]  # after api/v1
        method = request.method
        body = request.body if isinstance(request.body, dict) else {}
        token_actor, valid = self.actor_of(request)
        if method in ("POST", "PUT", "PATCH"):
            if not valid:
                return 401, {"error": "a valid token is needed"}
            if token_actor is not None:
                named = body.get("actor")
                if named is not None and named != token_actor:
                    return 403, {"error": f"the token is {token_actor}'s"}
                body["actor"] = token_actor
        actor = body.get("actor", "owner")
        match method, parts:
            case "GET", ["whoami"]:
                if self.whoami_missing:
                    return 404, {"error": "no such path"}
                if self.tokens is None:
                    return 200, {"identity": False, "actor": None}
                if not valid or token_actor is None:
                    return 401, {"error": "a valid token is needed"}
                return 200, {"identity": True, "actor": token_actor}
            case "GET", ["boards"]:
                with self.lock:
                    return 200, {
                        "boards": [
                            {"key": b.key, "name": b.name, "created": b.created}
                            for b in self.boards.values()
                        ]
                    }
            case "POST", ["boards"]:
                return 201, self.create_board(body["key"], body.get("workflow"), actor)
            case "GET", ["boards", key, "workflow"]:
                with self.lock:
                    return 200, self.board(key).workflow
            case "PUT", ["boards", key, "workflow"]:
                return 200, self.replace_workflow(key, body["workflow"], actor)
            case "POST", ["boards", key, "delete"]:
                return 200, self.delete_board(key, actor)
            case "GET", ["boards", key, "cards"]:
                with self.lock:
                    board = self.board(key)
                    cards = sorted(board.cards.values(), key=lambda state: state["id"])
                    return 200, {
                        "cards": [self.card_json(state, body=False) for state in cards]
                    }
            case "POST", ["boards", key, "cards"]:
                card_type = body.get("type")
                if card_type is not None and not isinstance(card_type, str):
                    return 400, {"error": "type must be a string"}
                return 201, self.create_card(key, body["title"], actor, type=card_type)
            case "GET", ["boards", key, "cards", card]:
                with self.lock:
                    return 200, self.card_json(self.card_state(key, card)[1], body=True)
            case "PATCH", ["boards", key, "cards", card]:
                with self.lock:
                    current = self.card_state(key, card)[1]["revision"]
                    if body.get("revision") != current:
                        raise problem(409, "stale revision")
                    fields = {
                        name: value
                        for name, value in body.items()
                        if name not in ("revision", "actor")
                    }
                    return 200, self.edit(key, card, actor, **fields)
            case "POST", ["boards", key, "cards", card, "move"]:
                return 200, self.move(
                    key,
                    card,
                    body["lane"],
                    actor,
                    body.get("revision"),
                    body.get("lane_revision"),
                )
            case "PUT", ["boards", key, "cards", card, "eta"]:
                return 200, self.set_card_eta(
                    key,
                    card,
                    actor,
                    body.get("eta"),
                    body.get("eta_status"),
                    body.get("eta_note"),
                )
            case "POST", ["boards", key, "cards", card, "runs"]:
                lane_revision = body.get("lane_revision")
                if type(lane_revision) is not int or lane_revision < 1:
                    return 400, {"error": "lane_revision must be a positive integer"}
                return 201, self.claim(
                    key, card, actor, lane_revision, body.get("reporter")
                )
            case "GET", ["boards", key, "cards", card, "runs", run]:
                return 200, self.get_run(key, card, run)
            case "POST", ["boards", key, "cards", card, "runs", run, "report"]:
                return 200, self.report(
                    key,
                    card,
                    run,
                    body.get("state", ""),
                    actor,
                    body.get("note"),
                    body.get("cost_usd"),
                    body.get("question"),
                )
        return 404, {"error": "no such path"}

    def stream(self, handler: _Handler) -> None:
        subscriber: queue.Queue[JSON] = queue.Queue()
        with self.lock:
            generation = self.stream_generation
            self.subscribers.append(subscriber)
        try:
            handler.send_response(200)
            handler.send_header("Content-Type", "text/event-stream")
            handler.send_header("Cache-Control", "no-cache")
            handler.end_headers()
            handler.wfile.write(b": open\n\n")
            handler.wfile.flush()
            last_ping = time.monotonic()
            while self.stream_generation == generation:
                try:
                    event = subscriber.get(timeout=0.05)
                except queue.Empty:
                    event = None
                if self.stream_silent:
                    continue
                if event is not None:
                    data = json.dumps(event)
                    message = (
                        f"event: {event['kind']}\nid: {event['id']}\ndata: {data}\n\n"
                    )
                    handler.wfile.write(message.encode())
                    handler.wfile.flush()
                if time.monotonic() - last_ping >= self.ping_interval:
                    last_ping = time.monotonic()
                    ping = json.dumps({"kind": "stream.ping", "at": now()})
                    handler.wfile.write(
                        f"event: stream.ping\ndata: {ping}\n\n".encode()
                    )
                    handler.wfile.flush()
        except OSError:
            pass
        finally:
            with self.lock:
                self.subscribers.remove(subscriber)


class _Handler(BaseHTTPRequestHandler):
    kaban: FakeKaban
    protocol_version = "HTTP/1.0"

    def log_message(self, format: str, *args: Any) -> None:
        pass

    def _record(self) -> Request:
        split = urlsplit(self.path)
        length = int(self.headers.get("Content-Length") or 0)
        raw = self.rfile.read(length) if length else b""
        try:
            body = json.loads(raw) if raw else None
        except ValueError:
            body = raw
        request = Request(
            method=self.command,
            path=split.path,
            query=split.query,
            headers={name.lower(): value for name, value in self.headers.items()},
            body=body,
            at=time.monotonic(),
        )
        with self.kaban.lock:
            self.kaban.requests.append(request)
        return request

    def _answer(self, status: int, body: Any) -> None:
        data = body if isinstance(body, bytes) else json.dumps(body).encode()
        self.send_response(status)
        content_type = "text/html" if isinstance(body, bytes) else "application/json"
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def _handle(self) -> None:
        kaban = self.kaban
        request = self._record()
        action = kaban.hook(request) if kaban.hook is not None else None
        if isinstance(action, Respond):
            self._answer(action.status, action.body)
            return
        if isinstance(action, Delay):
            time.sleep(action.seconds)
        if request.method == "GET" and request.path == "/api/v1/events/stream":
            kaban.stream(self)
            return
        if not request.path.startswith("/api/v1/"):
            self._answer(404, {"error": "no such path"})
            return
        if request.method in ("POST", "PUT", "PATCH") and not request.headers.get(
            "content-type", ""
        ).startswith("application/json"):
            self._answer(415, {"error": "JSON only"})
            return
        try:
            status, body = kaban.route(request)
        except Problem as failure:
            status, body = failure.status, failure.body
        except (KeyError, TypeError) as error:
            status, body = 400, {"error": f"bad request: {error}"}
        if isinstance(action, DropAnswer):
            self.connection.shutdown(socket.SHUT_RDWR)
            return
        if isinstance(action, HoldAnswer):
            time.sleep(action.seconds)
        self._answer(status, body)

    def do_GET(self) -> None:
        self._handle()

    def do_POST(self) -> None:
        self._handle()

    def do_PUT(self) -> None:
        self._handle()

    def do_PATCH(self) -> None:
        self._handle()


def query_of(request: Request) -> dict[str, list[str]]:
    return parse_qs(request.query)
