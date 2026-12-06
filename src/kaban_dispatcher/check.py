"""`--check`: the configuration and what the dispatcher can see of the server."""

from collections.abc import Collection

from kaban_dispatcher.dispatch import read_skill, skill_candidate_paths
from kaban_dispatcher.errors import Refused, TokenRefused, Transient
from kaban_dispatcher.model import Lane
from kaban_dispatcher.rules import OUTSIDE_TEXT_RUNNER, served_lane
from kaban_dispatcher.services import Services
from kaban_dispatcher.start import identity_problem


def _effective_runner(
    runner: str | None, profiles: Collection[str], default_runner: str | None
) -> str | None:
    if runner is not None and runner in profiles:
        return runner
    if default_runner is not None and default_runner in profiles:
        return default_runner
    return None


def _lane_runners_for_profiles(
    lane: Lane, profiles: Collection[str], default_runner: str | None = None
) -> set[str]:
    """Runners in `profiles` that can serve `lane` (base or `skills_by_type`)."""
    runners: set[str] = set()
    base = _effective_runner(lane.runner, profiles, default_runner)
    if base is not None:
        runners.add(base)
    for _, route in lane.skills_by_type:
        raw = route.runner if route.runner is not None else lane.runner
        eff = _effective_runner(raw, profiles, default_runner)
        if eff is not None:
            runners.add(eff)
    return runners


def _lane_skills_for_profiles(
    lane: Lane, profiles: Collection[str], default_runner: str | None = None
) -> list[str]:
    """Distinct skill names on `lane` whose effective runner is in `profiles`."""
    skills: list[str] = []
    seen: set[str] = set()
    if _effective_runner(lane.runner, profiles, default_runner) is not None:
        base_skill = lane.skill if lane.skill is not None else lane.slug
        seen.add(base_skill)
        skills.append(base_skill)
    for _, route in lane.skills_by_type:
        effective_runner = route.runner if route.runner is not None else lane.runner
        if (
            _effective_runner(effective_runner, profiles, default_runner) is not None
            and route.skill not in seen
        ):
            seen.add(route.skill)
            skills.append(route.skill)
    return skills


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
            if served_lane(
                workflow,
                lane.slug,
                settings.profiles,
                default_runner=settings.default_runner,
            )
            is not None
        ]
        for lane in lanes:
            used.update(
                _lane_runners_for_profiles(
                    lane, settings.profiles, settings.default_runner
                )
            )
        if lanes and OUTSIDE_TEXT_RUNNER in settings.profiles:
            used.add(OUTSIDE_TEXT_RUNNER)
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
            for skill_name in _lane_skills_for_profiles(
                lane, settings.profiles, settings.default_runner
            ):
                if read_skill(settings.skills_dirs, skill_name) is None:
                    found += 1
                    candidates = skill_candidate_paths(settings.skills_dirs, skill_name)
                    if candidates:
                        searched = ", ".join(str(path) for path in candidates)
                        message = (
                            f"the skill file for {skill_name} is missing or cannot "
                            f"be read; searched: {searched}"
                        )
                    else:
                        message = (
                            f"the skill file for {skill_name} is missing or cannot "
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
    has_server_token = (
        settings.server.token_file is not None or settings.server.token_ref is not None
    )
    if identity.identity:
        for name, profile in settings.profiles.items():
            if (
                profile.reporter_token_file is None
                and profile.reporter_token_ref is None
            ):
                problems += 1
                log.emit(
                    "check.problem",
                    f"profile {name} has no reporter_token_file or reporter_token_ref "
                    "while server identity is on",
                    subject="profile",
                    reason="reporter-token-missing",
                )
    elif has_server_token:
        for name, profile in settings.profiles.items():
            if (
                profile.reporter_token_file is None
                and profile.reporter_token_ref is None
            ):
                log.emit(
                    "check.note",
                    f"profile {name} has no reporter_token_file or reporter_token_ref "
                    "(server identity is off)",
                    subject="profile",
                    profile=name,
                    reason="reporter-token-missing",
                )
    return 6 if problems else 0
