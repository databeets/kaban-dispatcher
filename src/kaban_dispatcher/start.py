"""The start: reaching the server and the identity check."""

import asyncio
import time

from kaban_dispatcher.errors import Refused, RequestError, TokenRefused, Transient
from kaban_dispatcher.model import Identity
from kaban_dispatcher.services import Services


def identity_problem(services: Services, identity: Identity) -> int | None:
    """Exit status 3 when the token is another actor's; None when it passes."""
    actor = services.settings.actor
    if identity.identity and identity.actor != actor:
        if services.settings.server.token_ref is not None:
            source = "from server.token_ref"
        else:
            source = "in server.token_file"
        services.log.emit(
            "config.invalid",
            f"actor: the token {source} is the token of {identity.actor}, "
            f"not of {actor}",
            key="actor",
        )
        return 3
    return None


async def reach_server(services: Services) -> bool:
    """`GET /api/v1/boards` until answered, for at most `start_timeout` seconds."""
    deadline = time.monotonic() + services.settings.timing.start_timeout
    backoff = services.backoff()
    while True:
        try:
            await services.api.boards()
        except (Transient, Refused) as error:
            if not await _wait_again(services, error, deadline, backoff.next()):
                return False
            continue
        services.log.emit("server.reachable", "the server answered")
        return True


async def check_identity(services: Services) -> int | None:
    """`GET /api/v1/whoami`; an exit status when the start must end, else None."""
    deadline = time.monotonic() + services.settings.timing.start_timeout
    backoff = services.backoff()
    while True:
        try:
            identity = await services.api.whoami()
        except TokenRefused:
            return 5
        except (Transient, Refused) as error:
            if not await _wait_again(services, error, deadline, backoff.next()):
                return 4
            continue
        return identity_problem(services, identity)


async def _wait_again(
    services: Services, error: RequestError, deadline: float, delay: float
) -> bool:
    """Log the failure; wait before the next attempt, or False when time is up."""
    left = deadline - time.monotonic()
    if left <= 0:
        services.request_failed(error, None)
        return False
    delay = min(delay, left)
    services.request_failed(error, delay)
    await asyncio.sleep(delay)
    return True
