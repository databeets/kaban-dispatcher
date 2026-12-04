"""`--check`: the configuration and what the dispatcher can see of the server."""

from kaban_dispatcher.dispatch import read_skill, skill_candidate_paths
from kaban_dispatcher.errors import Refused, TokenRefused, Transient
from kaban_dispatcher.rules import served_lane
from kaban_dispatcher.services import Services
from kaban_dispatcher.start import identity_problem


async def run_check(services: Services) -> int:
    """Read only; log one line per finding; return the exit status."""
    api = services.api
    log = services.log
    settings = services.settings
    try:
        listed = await api.boards()
    except (Transient, Refused) as error:
        services.request_failed(error, None)
        return 4
    log.emit("server.reachable", "the server answered")
    try:
        identity = await api.whoami()
        status = identity_problem(services, identity)
    except TokenRefused:
        return 5
    except (Transient, Refused) as error:
        services.request_failed(error, None)
        return 4
    if status is not None:
        return status
    log.emit(
        "check.ok", "the server accepts the dispatcher's identity", subject="identity"
    )
    targets = sorted(settings.boards) if settings.boards is not None else listed
    used: set[str] = set()
    problems = 0
    for board in targets:
        if board not in listed:
            log.emit(
                "check.note",
                "the board is not on the server yet; it is served once it exists",
                board=board,
                subject="board",
                reason="board-missing",
            )
            continue
        try:
            workflow = await api.workflow(board)
        except (Transient, Refused) as error:
            services.request_failed(error, None, board=board)
            return 4
        lanes = [
            lane
            for lane in workflow.lanes.values()
            if served_lane(workflow, lane.slug, settings.profiles) is not None
        ]
        used.update(lane.runner for lane in lanes if lane.runner is not None)
        found = 0
        if lanes and settings.actor not in workflow.dispatchers:
            found += 1
            log.emit(
                "check.problem",
                f"{settings.actor} is not listed under actors.dispatcher",
                board=board,
                subject="board",
                reason="not-dispatcher",
            )
        for lane in lanes:
            if read_skill(settings.skills_dirs, lane.skill) is None:
                found += 1
                assert lane.skill is not None
                candidates = skill_candidate_paths(settings.skills_dirs, lane.skill)
                if candidates:
                    searched = ", ".join(str(path) for path in candidates)
                    message = (
                        f"the skill file for {lane.skill} is missing or cannot "
                        f"be read; searched: {searched}"
                    )
                else:
                    message = (
                        f"the skill file for {lane.skill} is missing or cannot "
                        "be read (unsafe skill name)"
                    )
                log.emit(
                    "check.problem",
                    message,
                    board=board,
                    subject="lane",
                    lane=lane.slug,
                    reason="skill-missing",
                )
        if not found:
            log.emit(
                "check.ok",
                f"{len(lanes)} served lane(s) on the board",
                board=board,
                subject="board",
            )
        problems += found
    for name in settings.profiles:
        if name not in used:
            log.emit(
                "check.note",
                "no served lane names this profile",
                subject="profile",
                profile=name,
                reason="profile-unused",
            )
    if identity.identity:
        for name, profile in settings.profiles.items():
            if profile.reporter_token_file is None:
                problems += 1
                log.emit(
                    "check.problem",
                    f"profile {name} has no reporter_token_file "
                    "while server identity is on",
                    subject="profile",
                    reason="reporter-token-missing",
                )
    elif settings.server.token_file is not None:
        for name, profile in settings.profiles.items():
            if profile.reporter_token_file is None:
                log.emit(
                    "check.note",
                    f"profile {name} has no reporter_token_file "
                    "(server identity is off)",
                    subject="profile",
                    profile=name,
                    reason="reporter-token-missing",
                )
    return 6 if problems else 0
