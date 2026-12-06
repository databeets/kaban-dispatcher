"""The command line: options, help, version, the start and the exit status."""

import asyncio
import fcntl
import os
import signal
import threading
import time
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path

from kaban_dispatcher import __version__
from kaban_dispatcher.adapters.base import Adapter
from kaban_dispatcher.adapters.router import AdapterRouter
from kaban_dispatcher.api import KabanApi
from kaban_dispatcher.check import run_check
from kaban_dispatcher.config import (
    DEFAULT_CONFIG_FILE,
    ConfigError,
    Secrets,
    Settings,
    databeets_config_dir,
    has_dispatcher_table,
    load_config,
    prepare_state_dir,
    settings_json,
)
from kaban_dispatcher.dispatch import Dispatcher
from kaban_dispatcher.log import Log
from kaban_dispatcher.services import Services, StopState
from kaban_dispatcher.start import check_identity, reach_server
from kaban_dispatcher.tokens import expand_user_path

USAGE = f"""\
Usage: kaban-dispatcher [--config <file>] [--check]
       kaban-dispatcher --help
       kaban-dispatcher --version

Listens to a Kaban server's event stream, claims a run when a card enters an
agent lane whose runner is one of its profiles, starts the profile's command,
and makes the move the board's workflow names for the outcome reported.

Options:
  --config <file>  the configuration file. Also written --config=<file>.
                   Without --config: $KABAN_DISPATCHER_CONFIG if set, else
                   ~/.config/databeets/dispatcher.toml (or
                   $XDG_CONFIG_HOME/databeets/dispatcher.toml) if it exists,
                   else ~/.config/databeets/config.toml (or $XDG_CONFIG_HOME)
                   if it exists with [dispatcher], [agents], [runners], or
                   [profiles], else {DEFAULT_CONFIG_FILE} in the working directory.
  --check          check the configuration and what the server shows, change
                   nothing, and exit
  --help           show this text and exit
  --version        show the version and exit

Exit statuses: 0 clean stop or check, 1 stopped with a run unreported or an
internal error, 2 usage, 3 configuration, 4 server not reached, 5 token refused,
6 the check found a problem on the server's side.
"""


class UsageError(Exception):
    pass


@dataclass(frozen=True)
class Args:
    config: Path
    check: bool = False
    help: bool = False
    version: bool = False


def default_config_path(env: Mapping[str, str] | None = None) -> Path:
    """Resolve the default configuration file path when `--config` is omitted."""
    environ = os.environ if env is None else env
    configured = environ.get("KABAN_DISPATCHER_CONFIG")
    if configured:
        return expand_user_path(configured, environ)
    config_dir = databeets_config_dir(environ)
    if config_dir is not None:
        dispatcher_toml = config_dir / "dispatcher.toml"
        if dispatcher_toml.exists():
            return dispatcher_toml
        shared_toml = config_dir / "config.toml"
        if has_dispatcher_table(shared_toml):
            return shared_toml
    return Path(DEFAULT_CONFIG_FILE)


def parse_args(argv: list[str], env: Mapping[str, str] | None = None) -> Args:
    config: str | None = None
    check = False
    if argv in (["--help"], ["--version"]):
        return Args(
            Path(DEFAULT_CONFIG_FILE),
            help=argv[0] == "--help",
            version=argv[0] == "--version",
        )
    index = 0
    while index < len(argv):
        arg = argv[index]
        if arg == "--config" or arg.startswith("--config="):
            if config is not None:
                raise UsageError("--config is given more than once")
            if arg == "--config":
                if index + 1 >= len(argv):
                    raise UsageError("--config needs a file")
                index += 1
                config = argv[index]
            else:
                config = arg.removeprefix("--config=")
            if config == "":
                raise UsageError("--config needs a file")
        elif arg == "--check":
            if check:
                raise UsageError("--check is given more than once")
            check = True
        elif arg in ("--help", "--version"):
            raise UsageError(f"{arg} is used alone")
        elif arg.startswith("-"):
            raise UsageError(f"unknown option {arg}")
        else:
            raise UsageError(f"unexpected argument {arg}")
        index += 1
    environ = os.environ if env is None else env
    resolved = (
        expand_user_path(config, environ)
        if config is not None
        else default_config_path(environ)
    )
    return Args(resolved, check=check)


def _load(args: Args, log: Log) -> tuple[Settings, Secrets, Adapter]:
    settings, secrets = load_config(args.config)
    adapter: Adapter = AdapterRouter(log, settings.config_dir)
    for profile in settings.profiles.values():
        errors = adapter.check(profile)
        if errors:
            raise errors[0]
    if not args.check:
        prepare_state_dir(settings)
        lock_state_dir(settings)
    if settings.log_file is not None:
        log.open_file(settings.log_file)  # a failure is one log.file-failed line
    return settings, secrets, adapter


# The lock on the state folder, held open (and so locked) until the process exits.
_held_locks: list[int] = []


def lock_state_dir(settings: Settings) -> None:
    """One dispatcher per state folder: an exclusive lock on `<state_dir>/lock`."""
    path = settings.state_dir / "lock"
    try:
        fd = os.open(path, os.O_RDWR | os.O_CREAT, 0o600)
    except OSError as error:
        raise ConfigError(
            "state_dir", f"state_dir: cannot open {path}: {error.strerror}"
        ) from None
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        os.close(fd)
        raise ConfigError(
            "state_dir",
            f"state_dir: another dispatcher is using the state folder "
            f"{settings.state_dir}",
        ) from None
    _held_locks.append(fd)


def run(argv: list[str]) -> int:
    log = Log()

    def thread_error(hook: threading.ExceptHookArgs) -> None:
        """An error in a helper thread: one JSON line, never a traceback."""
        log.emit(
            "run.internal-error",
            "internal error in a helper thread",
            error_type=hook.exc_type.__name__,
            error=str(hook.exc_value),
        )

    threading.excepthook = thread_error
    try:
        args = parse_args(argv)
    except UsageError as error:
        log.emit("usage.error", f"{error}; see kaban-dispatcher --help")
        return 2
    if args.help:
        print(USAGE, end="")
        return 0
    if args.version:
        print(f"kaban-dispatcher {__version__}")
        return 0
    try:
        settings, secrets, adapter = _load(args, log)
    except ConfigError as error:
        log.emit("config.invalid", error.message, key=error.key)
        return 3
    log.emit(
        "dispatcher.started",
        "checking" if args.check else "started",
        version=__version__,
        actor=settings.actor,
        pid=os.getpid(),
        settings=settings_json(settings),
    )
    for warning in settings.warnings:
        key = warning.split(":", 1)[0] if ":" in warning else None
        log.emit("config.unknown_key", warning, key=key)
    try:
        status = asyncio.run(_main(settings, secrets, log, adapter, args.check))
    except Exception as error:  # the top-level handler
        log.emit(
            "dispatcher.stopping",
            f"internal error: {type(error).__name__}: {error}",
            level="error",
            reason="internal-error",
            signal=None,
        )
        status = 1
    log.emit(
        "dispatcher.stopped", f"stopped with exit status {status}", exit_status=status
    )
    log.close()
    return status


def _services(
    settings: Settings, secrets: Secrets, log: Log, adapter: Adapter, stop: StopState
) -> Services:
    def token_refused(method: str, path: str) -> None:
        stop.token_refused = True
        if log.once("token.refused"):
            if secrets.dispatcher_token is None:
                message = (
                    "the server wants a token and neither server.token_file "
                    "nor server.token_ref is set"
                )
            elif settings.server.token_ref is not None:
                message = "the server refused the token read from server.token_ref"
            else:
                message = "the server refused the token read from server.token_file"
            log.emit("token.refused", message, method=method, path=path)
        if stop.serving and not stop.stopping:
            begin_stop(log, stop, settings, "token-refused", None)

    api = KabanApi(
        settings.server.base_url,
        secrets.dispatcher_token,
        settings.timing.request_timeout,
        on_token_refused=token_refused,
    )
    return Services(settings, secrets, api, log, adapter, stop)


def begin_stop(
    log: Log, stop: StopState, settings: Settings, reason: str, signal_name: str | None
) -> None:
    stop.reason = reason
    stop.signal = signal_name
    stop.deadline = time.monotonic() + settings.timing.stop_timeout
    log.emit(
        "dispatcher.stopping",
        "stopping" + (f" on {signal_name}" if signal_name else f" ({reason})"),
        reason=reason,
        signal=signal_name,
    )
    stop.event.set()


async def _main(
    settings: Settings, secrets: Secrets, log: Log, adapter: Adapter, check: bool
) -> int:
    stop = StopState()
    services = _services(settings, secrets, log, adapter, stop)
    if check:
        return await run_check(services)
    dispatcher = Dispatcher(services)
    loop = asyncio.get_running_loop()

    def on_signal(sig: signal.Signals) -> None:
        if stop.stopping:
            dispatcher.kill_all()
            return
        begin_stop(log, stop, settings, "signal", sig.name)

    for sig in (signal.SIGTERM, signal.SIGINT):
        loop.add_signal_handler(sig, on_signal, sig)
    starting = asyncio.create_task(_start(services))
    stopped = asyncio.create_task(stop.event.wait())
    await asyncio.wait({starting, stopped}, return_when=asyncio.FIRST_COMPLETED)
    stopped.cancel()
    if not starting.done():
        starting.cancel()
        return 5 if stop.token_refused else 0
    status = starting.result()
    if status is not None:
        return status
    stop.serving = True  # from here on a refused token stops it like a signal
    return await dispatcher.run()


async def _start(services: Services) -> int | None:
    if not await reach_server(services):
        return 4
    return await check_identity(services)
