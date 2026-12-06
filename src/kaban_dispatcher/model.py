"""Small parsed views of the server's JSON: only the keys the dispatcher reads."""

import fnmatch
import json
import re
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

from kaban_dispatcher.errors import Malformed

OPEN_STATES = ("claimed", "running")
OUTCOMES = ("done", "needs-input", "failed")
_CARD_NUMBER = re.compile(r"[a-z]+-([0-9]+)")


def _object(value: Any, what: str) -> dict[str, Any]:
    if not isinstance(value, dict):
        raise Malformed(f"{what} is not an object")
    return value


def _string(data: Mapping[str, Any], key: str, what: str) -> str:
    value = data.get(key)
    if not isinstance(value, str):
        raise Malformed(f"{what} has no string {key}")
    return value


def _optional_string(data: Mapping[str, Any], key: str, what: str) -> str | None:
    if key not in data:
        raise Malformed(f"{what} has no {key}")
    value = data[key]
    if value is not None and not isinstance(value, str):
        raise Malformed(f"{what} has a {key} that is not a string")
    return value


def _integer(data: Mapping[str, Any], key: str, what: str) -> int:
    value = data.get(key)
    if type(value) is not int:
        raise Malformed(f"{what} has no integer {key}")
    return value


@dataclass(frozen=True)
class SkillRoute:
    skill: str
    runner: str | None = None


@dataclass(frozen=True)
class Lane:
    slug: str
    kind: str
    skill: str | None
    runner: str | None
    skills_by_type: tuple[tuple[str, SkillRoute], ...] = ()

    def resolve_skill_runner(
        self, card_type: str | None
    ) -> tuple[str | None, str | None]:
        """Resolve `(skill, runner)` for `card_type`: exact match, glob, or fallback."""
        if card_type is not None and self.skills_by_type:
            for pattern, route in self.skills_by_type:
                if pattern == card_type:
                    runner = route.runner if route.runner is not None else self.runner
                    return route.skill, runner
            for pattern, route in self.skills_by_type:
                if fnmatch.fnmatchcase(card_type, pattern):
                    runner = route.runner if route.runner is not None else self.runner
                    return route.skill, runner
        return self.skill, self.runner

    def possible_runners(self) -> frozenset[str]:
        """All non-None runners referenced by `runner` or `skills_by_type`."""
        runners = {
            route.runner for _, route in self.skills_by_type if route.runner is not None
        }
        if self.runner is not None:
            runners.add(self.runner)
        return frozenset(runners)

    def possible_skills(self) -> frozenset[str]:
        """All non-None skills referenced by `skill` or `skills_by_type`."""
        skills = {route.skill for _, route in self.skills_by_type}
        if self.skill is not None:
            skills.add(self.skill)
        return frozenset(skills)


@dataclass(frozen=True)
class Workflow:
    lanes: Mapping[str, Lane]
    dispatchers: tuple[str, ...]
    outcomes: Mapping[str, Mapping[str, str | None]]
    fingerprint: str

    def lane_kind(self, slug: str) -> str | None:
        lane = self.lanes.get(slug)
        return None if lane is None else lane.kind

    def target(self, lane: str, outcome: str) -> str | None:
        return self.outcomes.get(lane, {}).get(outcome)


def _parse_skills_by_type(
    lane: Mapping[str, Any],
) -> tuple[tuple[str, SkillRoute], ...]:
    raw = lane.get("skills_by_type")
    if raw is None:
        return ()
    mapping = _object(raw, "lane skills_by_type")
    routes: list[tuple[str, SkillRoute]] = []
    for pattern, target in mapping.items():
        if not isinstance(pattern, str) or not pattern:
            raise Malformed("lane skills_by_type has an invalid pattern")
        if isinstance(target, str):
            routes.append((pattern, SkillRoute(skill=target)))
        elif isinstance(target, dict):
            skill = _string(target, "skill", "lane skill route")
            runner_value = target.get("runner")
            if runner_value is not None and not isinstance(runner_value, str):
                raise Malformed("lane skill route has a runner that is not a string")
            routes.append((pattern, SkillRoute(skill=skill, runner=runner_value)))
        else:
            raise Malformed("lane skills_by_type route must be a string or object")
    return tuple(routes)


def parse_workflow(value: Any) -> Workflow:
    data = _object(value, "workflow")
    lanes_value = data.get("lanes")
    if not isinstance(lanes_value, list):
        raise Malformed("workflow has no lanes list")
    lanes: dict[str, Lane] = {}
    for item in lanes_value:
        lane = _object(item, "lane")
        slug = _string(lane, "slug", "lane")
        lanes[slug] = Lane(
            slug=slug,
            kind=_string(lane, "kind", "lane"),
            skill=_optional_string(lane, "skill", "lane"),
            runner=_optional_string(lane, "runner", "lane"),
            skills_by_type=_parse_skills_by_type(lane),
        )
    actors = _object(data.get("actors"), "workflow actors")
    dispatchers = actors.get("dispatcher")
    if not isinstance(dispatchers, list) or not all(
        isinstance(name, str) for name in dispatchers
    ):
        raise Malformed("workflow has no actors.dispatcher list")
    outcomes_value = _object(data.get("outcomes", {}), "workflow outcomes")
    outcomes: dict[str, dict[str, str | None]] = {}
    for lane_slug, targets_value in outcomes_value.items():
        targets = _object(targets_value, "outcome targets")
        outcomes[lane_slug] = {
            outcome: target if isinstance(target, str) else None
            for outcome, target in targets.items()
        }
    return Workflow(
        lanes=lanes,
        dispatchers=tuple(dispatchers),
        outcomes=outcomes,
        fingerprint=json.dumps(data, sort_keys=True),
    )


@dataclass(frozen=True)
class RunSummary:
    """The run of a card's current visit, as a card shows it."""

    id: str
    state: str
    runner: str | None
    claimed_by: str
    claimed: str
    started: str | None = None

    @property
    def open(self) -> bool:
        return self.state in OPEN_STATES


def parse_run_summary(value: Any) -> RunSummary:
    data = _object(value, "run")
    return RunSummary(
        id=_string(data, "id", "run"),
        state=_string(data, "state", "run"),
        runner=_optional_string(data, "runner", "run"),
        claimed_by=_string(data, "claimed_by", "run"),
        claimed=_string(data, "claimed", "run"),
        started=data.get("started") if isinstance(data.get("started"), str) else None,
    )


@dataclass(frozen=True)
class Card:
    id: str
    board: str
    lane: str
    lane_revision: int
    depends_on: tuple[str, ...]
    run: RunSummary | None
    ai_budget_usd: float | None
    repo: str | None = None
    change: str | None = None
    type: str | None = None
    source: str | None = None

    @property
    def number(self) -> int:
        found = _CARD_NUMBER.fullmatch(self.id)
        return int(found.group(1)) if found else 0


def is_outside_text_parts(card_type: str | None, source: str | None) -> bool:
    """Whether a card's type or source marks it as untrusted outside text."""
    if card_type is not None:
        if card_type.startswith("duty:"):
            return False
        if card_type == "slack-amy" or card_type.startswith(("slack-", "inbox:email")):
            return True
    if source is not None:
        src = source.strip().lower()
        if (
            src.startswith(
                (
                    "slack://",
                    "email://",
                    "mailto:",
                    "https://github.com/",
                    "https://calendar.",
                )
            )
            or ".slack.com/" in src
            or "slack.com/archives/" in src
        ):
            return True
    return False


def is_outside_text(card: Card) -> bool:
    """Whether `card` comes from an outside-text source and needs tight tools."""
    return is_outside_text_parts(card.type, card.source)


def parse_card(value: Any) -> Card:
    data = _object(value, "card")
    depends_on = data.get("depends_on")
    if not isinstance(depends_on, list) or not all(
        isinstance(item, str) for item in depends_on
    ):
        raise Malformed("card has no depends_on list")
    if "run" not in data:
        raise Malformed("card has no run")
    run_value = data["run"]
    budget = data.get("ai_budget_usd")
    if type(budget) not in (int, float):
        budget = None
    repo = data.get("repo")
    if not isinstance(repo, str):
        repo = None
    change = data.get("change")
    if not isinstance(change, str):
        change = None
    card_type = data.get("type")
    if not isinstance(card_type, str):
        card_type = None
    source = data.get("source")
    if not isinstance(source, str):
        source = None
    return Card(
        id=_string(data, "id", "card"),
        board=_string(data, "board", "card"),
        lane=_string(data, "lane", "card"),
        lane_revision=_integer(data, "lane_revision", "card"),
        depends_on=tuple(depends_on),
        run=None if run_value is None else parse_run_summary(run_value),
        ai_budget_usd=budget,
        repo=repo,
        change=change,
        type=card_type,
        source=source,
    )


def parse_card_list(value: Any) -> list[Card]:
    data = _object(value, "card list")
    cards = data.get("cards")
    if not isinstance(cards, list):
        raise Malformed("card list has no cards")
    return sorted((parse_card(card) for card in cards), key=lambda card: card.number)


def parse_board_keys(value: Any) -> list[str]:
    data = _object(value, "board list")
    boards = data.get("boards")
    if not isinstance(boards, list):
        raise Malformed("board list has no boards")
    return sorted(_string(_object(board, "board"), "key", "board") for board in boards)


@dataclass(frozen=True)
class Run:
    """A whole run, as `GET .../runs/<run>`, a claim or a report answers it."""

    id: str
    board: str
    card: str
    lane: str
    lane_revision: int
    state: str
    skill: str | None
    runner: str | None
    claimed_by: str
    claimed: str
    end_reason: str | None
    ended_by: str | None
    raw: Mapping[str, Any]

    @property
    def open(self) -> bool:
        return self.state in OPEN_STATES


def parse_run(value: Any) -> Run:
    data = _object(value, "run")
    return Run(
        id=_string(data, "id", "run"),
        board=_string(data, "board", "run"),
        card=_string(data, "card", "run"),
        lane=_string(data, "lane", "run"),
        lane_revision=_integer(data, "lane_revision", "run"),
        state=_string(data, "state", "run"),
        skill=_optional_string(data, "skill", "run"),
        runner=_optional_string(data, "runner", "run"),
        claimed_by=_string(data, "claimed_by", "run"),
        claimed=_string(data, "claimed", "run"),
        end_reason=_optional_string(data, "end_reason", "run"),
        ended_by=_optional_string(data, "ended_by", "run"),
        raw=data,
    )


@dataclass(frozen=True)
class Identity:
    identity: bool
    actor: str | None


def parse_identity(value: Any) -> Identity:
    data = _object(value, "whoami")
    identity = data.get("identity")
    if not isinstance(identity, bool):
        raise Malformed("whoami has no identity")
    actor = data.get("actor")
    if actor is not None and not isinstance(actor, str):
        raise Malformed("whoami has an actor that is not a string")
    if identity and actor is None:
        raise Malformed("whoami has identity but no actor")
    return Identity(identity=identity, actor=actor)
