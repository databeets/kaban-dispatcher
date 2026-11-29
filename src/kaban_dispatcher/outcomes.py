"""The move the workflow names for a run's outcome."""

from collections.abc import Callable
from dataclasses import dataclass

from kaban_dispatcher.errors import ReadRefused, Refused, TokenRefused
from kaban_dispatcher.model import Run
from kaban_dispatcher.services import Services, Where


@dataclass(frozen=True)
class Ended:
    """A run that has ended, and the visit it belongs to."""

    board: str
    card: str
    run: str
    lane: str
    state: str
    end_reason: str | None
    ended_by: str | None
    lane_revision: int


def ended_from_run(run: Run, lane_revision: int | None = None) -> Ended:
    return Ended(
        board=run.board,
        card=run.card,
        run=run.id,
        lane=run.lane,
        state=run.state,
        end_reason=run.end_reason,
        ended_by=run.ended_by,
        lane_revision=run.lane_revision if lane_revision is None else lane_revision,
    )


def log_run_ended(services: Services, ended: Ended) -> None:
    services.log.emit(
        "run.ended",
        f"the run ended {ended.state} ({ended.end_reason}) by {ended.ended_by}",
        board=ended.board,
        card=ended.card,
        run=ended.run,
        state=ended.state,
        end_reason=ended.end_reason,
        ended_by=ended.ended_by,
    )


def _skipped(services: Services, ended: Ended, reason: str, message: str) -> None:
    services.log.emit(
        "move.skipped",
        message,
        board=ended.board,
        card=ended.card,
        run=ended.run,
        outcome=ended.state,
        reason=reason,
    )


def _refused(
    services: Services,
    ended: Ended,
    target: str | None,
    status: int,
    reason: str | None = None,
    text: str | None = None,
) -> None:
    services.log.emit(
        "move.refused",
        f"the server refused the {ended.state} move with {status}"
        + (f": {text}" if text else ""),
        board=ended.board,
        card=ended.card,
        run=ended.run,
        outcome=ended.state,
        to=target,
        status=status,
        reason=reason,
    )


async def outcome_move(
    services: Services, ended: Ended, board_gone: Callable[[], bool]
) -> None:
    """Move the card where the workflow's outcomes name, from a fresh read of it."""
    if board_gone():
        _skipped(services, ended, "board-deleted", "the board was deleted; no move")
        return
    if ended.end_reason == "card-moved":
        _skipped(services, ended, "card-moved", "the card was moved out of the lane")
        return
    api = services.api
    where: Where = {"board": ended.board, "card": ended.card, "run": ended.run}
    try:
        workflow = await services.read(lambda: api.workflow(ended.board), **where)
    except ReadRefused:
        return  # logged as request.failed; the move is not made
    except TokenRefused:
        return
    if workflow is None:
        _refused(services, ended, None, 404)
        return
    if board_gone():
        _skipped(services, ended, "board-deleted", "the board was deleted; no move")
        return
    target = workflow.target(ended.lane, ended.state)
    if target is None:
        _skipped(
            services,
            ended,
            "no-target",
            f"the workflow names no lane for {ended.state} from {ended.lane}",
        )
        return
    actor = services.settings.actor
    try:
        await services.retry(
            lambda: api.move(
                ended.board, ended.card, actor, target, ended.lane_revision
            ),
            **where,
        )
    except Refused as error:
        stale_visit = "card" in error.body or error.reason == "lane-revision"
        if error.status == 409 and stale_visit:
            _skipped(
                services,
                ended,
                "card-elsewhere",
                "the card has left the visit the run belonged to; no move",
            )
        else:
            text = error.body.get("error")
            _refused(
                services,
                ended,
                target,
                error.status or 0,
                error.reason,
                text if isinstance(text, str) else None,
            )
        return
    except TokenRefused:
        return
    services.log.emit(
        "card.moved",
        f"moved the card from {ended.lane} to {target} for {ended.state}",
        board=ended.board,
        card=ended.card,
        run=ended.run,
        outcome=ended.state,
        **{"from": ended.lane, "to": target},
    )
