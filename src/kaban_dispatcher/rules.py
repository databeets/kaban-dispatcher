"""Which cards are claimed: the candidate rules, as pure functions over parsed JSON."""

import re
from collections.abc import Callable, Collection, Mapping, Sequence
from dataclasses import dataclass, field

from kaban_dispatcher.model import (
    Card,
    Lane,
    Workflow,
    is_outside_text_parts,
)
from kaban_dispatcher.model import (
    is_outside_text as is_outside_text,
)

OUTSIDE_TEXT_RUNNER = "outside-text"

_SAFE_SKILL = re.compile(r"[A-Za-z0-9_][A-Za-z0-9._-]*")

type CardKey = tuple[str, str]
type VisitKey = tuple[str, str, int]
type RunKey = tuple[str, str, str]
type SkillLookup = Callable[[str | None], bytes | None]


def safe_skill_name(name: str) -> bool:
    """Letters, digits, `.`, `_` and `-`, not starting with `.`, not holding `..`."""
    return _SAFE_SKILL.fullmatch(name) is not None and ".." not in name


class _UnsetType:
    pass


_UNSET = _UnsetType()


def served_lane(
    workflow: Workflow,
    slug: str,
    profiles: Collection[str],
    *,
    card_type: str | None | _UnsetType = _UNSET,
    default_runner: str | None = None,
    card: Card | None = None,
) -> Lane | None:
    """The lane when served for `card_type`, or potentially served when omitted."""
    lane = workflow.lanes.get(slug)
    if lane is None or lane.kind != "agent":
        return None
    if card is not None:
        return (
            lane
            if resolve_card_target(
                lane,
                card.type,
                profiles,
                default_runner=default_runner,
                card=card,
            )
            is not None
            else None
        )
    if isinstance(card_type, _UnsetType):
        if default_runner is not None and default_runner in profiles:
            return lane
        return lane if lane.possible_runners() & set(profiles) else None
    return (
        lane
        if resolve_card_target(
            lane,
            card_type,
            profiles,
            default_runner=default_runner,
        )
        is not None
        else None
    )


def resolve_card_target(
    lane: Lane,
    card_type: str | None,
    profiles: Collection[str],
    *,
    default_runner: str | None = None,
    card: Card | None = None,
) -> tuple[str, str] | None:
    """Return `(skill_name, runner)` if `lane` serves `card_type` under `profiles`."""
    if lane.kind != "agent":
        return None
    skill_name, runner = lane.resolve_skill_runner(card_type)
    if skill_name is None:
        skill_name = lane.slug
    if runner is None or runner not in profiles:
        if default_runner is not None and default_runner in profiles:
            runner = default_runner
        else:
            return None
    outside = (
        is_outside_text(card)
        if card is not None
        else is_outside_text_parts(card_type, None)
    )
    if outside and OUTSIDE_TEXT_RUNNER in profiles:
        runner = OUTSIDE_TEXT_RUNNER
    return skill_name, runner


def is_blocked(card: Card, cards_by_id: Mapping[str, Card], workflow: Workflow) -> bool:
    """Whether any card it depends on is not in a lane of kind `done`."""
    for dependency in card.depends_on:
        other = cards_by_id.get(dependency)
        if other is None or workflow.lane_kind(other.lane) != "done":
            return True
    return False


@dataclass
class Slots:
    """Runs in progress, in all and per profile, against their limits."""

    max_runs: int
    max_parallel: Mapping[str, int]
    in_progress: dict[str, int] = field(default_factory=dict)

    def free(self, profile: str) -> bool:
        total = sum(self.in_progress.values())
        mine = self.in_progress.get(profile, 0)
        return total < self.max_runs and mine < self.max_parallel.get(profile, 0)

    def take(self, profile: str) -> None:
        self.in_progress[profile] = self.in_progress.get(profile, 0) + 1


@dataclass(frozen=True)
class Claim:
    card: Card
    lane: Lane
    skill: bytes
    skill_name: str | None
    runner: str


@dataclass(frozen=True)
class Skip:
    card: Card
    lane: Lane
    reason: str  # has-run, blocked, skill-missing, no-slot
    skill_name: str | None = None
    runner: str | None = None


@dataclass(frozen=True)
class CatchUp:
    card: Card
    lane: Lane


type Action = Claim | Skip | CatchUp


@dataclass(frozen=True)
class View:
    """What the dispatcher knows of its own work when it decides."""

    actor: str
    profiles: Collection[str]
    held: Collection[CardKey]
    claiming: Collection[CardKey]
    attempted: Collection[VisitKey]
    caught_up: Collection[RunKey]
    stopping: bool
    given_up: Collection[VisitKey] = ()
    default_runner: str | None = None


def plan_board(
    board: str,
    workflow: Workflow,
    cards: Sequence[Card],
    view: View,
    slots: Slots,
    skill_lookup: SkillLookup,
    only: str | None = None,
) -> list[Action]:
    """The actions for a board's cards in served lanes, by ascending card number.

    `slots` is updated for every claim planned. With `only`, just that card is
    considered; the other cards still count for its dependencies.
    """
    cards_by_id = {card.id: card for card in cards}
    actions: list[Action] = []
    for card in sorted(cards, key=lambda card: card.number):
        if only is not None and card.id != only:
            continue
        lane = served_lane(
            workflow,
            card.lane,
            view.profiles,
            card_type=card.type,
            default_runner=view.default_runner,
            card=card,
        )
        if lane is None:
            continue
        action = decide(
            board, card, lane, cards_by_id, workflow, view, slots, skill_lookup
        )
        if action is not None:
            actions.append(action)
            if isinstance(action, Claim):
                slots.take(action.runner)
    return actions


def decide(
    board: str,
    card: Card,
    lane: Lane,
    cards_by_id: Mapping[str, Card],
    workflow: Workflow,
    view: View,
    slots: Slots,
    skill_lookup: SkillLookup,
) -> Action | None:
    """The steps of design decision 5 for one card in a served lane."""
    target = resolve_card_target(
        lane,
        card.type,
        view.profiles,
        default_runner=view.default_runner,
        card=card,
    )
    if target is None:
        return None
    skill_name, runner = target
    key = (board, card.id)
    visit = (board, card.id, card.lane_revision)
    run = card.run
    if key in view.held:
        return None
    # Its own claim whose answers were lost: a new claim finds and adopts it.
    readopt = (
        run is not None
        and run.claimed_by == view.actor
        and run.state == "claimed"
        and visit in view.given_up
    )
    if run is not None and run.claimed_by == view.actor and not readopt:
        if run.open:
            return None  # its own run that it does not hold: the lost-run rule
        if (board, card.id, run.id) not in view.caught_up:
            return CatchUp(card, lane)
    if run is not None and not readopt:
        return Skip(card, lane, "has-run", skill_name=skill_name, runner=runner)
    if key in view.claiming or visit in view.attempted:
        return None
    if is_blocked(card, cards_by_id, workflow):
        return Skip(card, lane, "blocked", skill_name=skill_name, runner=runner)
    skill = skill_lookup(skill_name)
    if skill is None:
        return Skip(card, lane, "skill-missing", skill_name=skill_name, runner=runner)
    if not slots.free(runner):
        return Skip(card, lane, "no-slot", skill_name=skill_name, runner=runner)
    if view.stopping:
        return None
    return Claim(card, lane, skill, skill_name=skill_name, runner=runner)
