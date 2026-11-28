"""The configuration file: loading, strict validation and the settings in effect."""

import math
import os
import re
import tomllib
import unicodedata
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from kaban_dispatcher.tokens import TokenFileError, holds_token, read_token_file

DEFAULT_CONFIG_FILE = "kaban-dispatcher.toml"
PLACEHOLDERS = ("board", "card", "run", "lane", "run_dir", "skill_file")

_BOARD_KEY = re.compile(r"[a-z][a-z0-9]{1,19}")
_ENV_NAME = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")
_SERVER_URL = re.compile(
    r"https?://(?:\[[0-9A-Fa-f:.]+\]|[A-Za-z0-9](?:[A-Za-z0-9.-]*[A-Za-z0-9])?)"
    r"(?::(?P<port>[0-9]{1,5}))?/?"
)
# Plain http:// carries a token only to these hosts, as the Kaban client's rule says;
# `localhost` is reached at 127.0.0.1 and `[::1]` is refused like any other host.
_SAFE_HTTP_HOSTS = ("127.0.0.1", "localhost")
# Group and others may neither read nor write the configuration or a token file.
_SHARED_BITS = 0o066
_LINE_BREAKS = ("\n", "\r", "\u2028", "\u2029", "\x0b", "\x0c", "\x85")


class ConfigError(Exception):
    """A configuration error; `key` is the key path of the value found wrong."""

    def __init__(self, key: str | None, message: str) -> None:
        super().__init__(message)
        self.key = key
        self.message = message


@dataclass(frozen=True)
class Timing:
    sweep_interval: float = 30
    stream_silence: float = 15
    request_timeout: float = 10
    retry_initial: float = 1
    retry_max: float = 30
    start_timeout: float = 30
    kill_grace: float = 10
    exit_grace: float = 30
    stop_timeout: float = 30


@dataclass(frozen=True)
class Server:
    url: str
    token_file: Path | None

    @property
    def base_url(self) -> str:
        """The address without a trailing `/`."""
        return self.url.rstrip("/")


@dataclass(frozen=True)
class Profile:
    name: str
    command: tuple[str, ...]
    reporter: str
    reporter_token_file: Path | None
    workdir: Path | None
    timeout: float
    max_parallel: int
    output_limit: int
    env: Mapping[str, str]
    inherit_env: tuple[str, ...] = ()


@dataclass(frozen=True)
class Settings:
    config_file: Path
    actor: str
    boards: tuple[str, ...] | None
    state_dir: Path
    skills_dir: Path
    max_runs: int
    log_file: Path | None
    server: Server
    timing: Timing
    profiles: Mapping[str, Profile]

    @property
    def config_dir(self) -> Path:
        return self.config_file.parent

    def serves_board(self, board: str) -> bool:
        return self.boards is None or board in self.boards


@dataclass(frozen=True)
class Secrets:
    """Tokens read from the configured files. Never logged."""

    dispatcher_token: str | None
    reporter_tokens: Mapping[str, str]


# Ranges of the timing keys: (default, lowest, highest).
_TIMING_RANGES: dict[str, tuple[float, float, float]] = {
    "sweep_interval": (30, 0.1, 86_400),
    "stream_silence": (15, 1, 3_600),
    "request_timeout": (10, 0.1, 300),
    "retry_initial": (1, 0.05, 60),
    "retry_max": (30, 0.05, 3_600),
    "start_timeout": (30, 0, 3_600),
    "kill_grace": (10, 0.1, 600),
    "exit_grace": (30, 0, 3_600),
    "stop_timeout": (30, 1, 3_600),
}


def key_path(parent: str, key: str | int) -> str:
    """Join a key path: keys by full stops, list positions in brackets."""
    if isinstance(key, int):
        return f"{parent}[{key}]"
    return f"{parent}.{key}" if parent else key


def is_actor_name(value: str) -> bool:
    """1 to 100 code points on one line, no outer whitespace, no control characters."""
    if not 1 <= len(value) <= 100 or value != value.strip():
        return False
    return not any(_is_control(char) for char in value)


def is_profile_name(value: str) -> bool:
    """1 to 100 code points on one line without control characters, as a runner."""
    return 1 <= len(value) <= 100 and not any(_is_control(char) for char in value)


def _is_control(char: str) -> bool:
    return char in _LINE_BREAKS or unicodedata.category(char) == "Cc"


def placeholder_error(text: str) -> str | None:
    """Why a command element's braces are wrong, or None when they are right."""
    index = 0
    while index < len(text):
        char = text[index]
        if char == "{":
            if text.startswith("{{", index):
                index += 2
                continue
            end = text.find("}", index)
            name = text[index + 1 : end] if end != -1 else None
            if name not in PLACEHOLDERS:
                return "an unknown placeholder or a lone brace"
            index = end + 1
            continue
        if char == "}":
            if text.startswith("}}", index):
                index += 2
                continue
            return "a lone closing brace"
        index += 1
    return None


def fill_placeholders(text: str, values: Mapping[str, str]) -> str:
    """Replace each placeholder by its value, `{{` by `{` and `}}` by `}`."""
    parts: list[str] = []
    index = 0
    while index < len(text):
        if text.startswith("{{", index):
            parts.append("{")
            index += 2
        elif text.startswith("}}", index):
            parts.append("}")
            index += 2
        elif text[index] == "{":
            end = text.index("}", index)
            parts.append(values[text[index + 1 : end]])
            index = end + 1
        else:
            parts.append(text[index])
            index += 1
    return "".join(parts)


class _Table:
    """One table of the file: typed reads with key paths, unknown keys refused."""

    def __init__(self, data: Mapping[str, Any], path: str) -> None:
        self.data = data
        self.path = path
        self.read: set[str] = set()

    def key(self, name: str) -> str:
        return key_path(self.path, name)

    def get(self, name: str) -> Any:
        self.read.add(name)
        return self.data.get(name)

    def has(self, name: str) -> bool:
        return name in self.data

    def refuse_unknown(self) -> None:
        for name in self.data:
            if name not in self.read:
                raise ConfigError(self.key(name), f"{self.key(name)}: unknown key")

    def string(self, name: str, *, required: bool = False) -> str | None:
        value = self.get(name)
        if value is None:
            if required:
                raise ConfigError(self.key(name), f"{self.key(name)}: required")
            return None
        if not isinstance(value, str):
            raise ConfigError(self.key(name), f"{self.key(name)}: must be a string")
        return value

    def number(self, name: str, default: float, low: float, high: float) -> float:
        value = self.get(name)
        if value is None:
            return default
        if type(value) not in (int, float) or not math.isfinite(value):
            raise ConfigError(self.key(name), f"{self.key(name)}: must be a number")
        if not low <= value <= high:
            raise ConfigError(
                self.key(name), f"{self.key(name)}: must be from {low} to {high}"
            )
        result: float = value
        return result

    def integer(self, name: str, default: int, low: int, high: int) -> int:
        value = self.get(name)
        if value is None:
            return default
        if type(value) is not int:
            raise ConfigError(self.key(name), f"{self.key(name)}: must be an integer")
        if not low <= value <= high:
            raise ConfigError(
                self.key(name), f"{self.key(name)}: must be from {low} to {high}"
            )
        return value

    def table(self, name: str) -> _Table:
        value = self.get(name)
        if value is None:
            value = {}
        if not isinstance(value, dict):
            raise ConfigError(self.key(name), f"{self.key(name)}: must be a table")
        return _Table(value, self.key(name))

    def path_value(
        self, name: str, base: Path, default: str | None = None
    ) -> Path | None:
        text = self.string(name)
        if text is None:
            text = default
        if text is None:
            return None
        if text == "" or "\x00" in text:
            raise ConfigError(self.key(name), f"{self.key(name)}: must be a path")
        return Path(os.path.abspath(base / text))


def _scan_for_tokens(value: Any, path: str) -> None:
    """Refuse token-shaped text anywhere in the file, naming the key only."""
    if isinstance(value, str):
        if holds_token(value):
            raise ConfigError(
                path,
                f"{path}: holds a token; tokens are read only from token files",
            )
    elif isinstance(value, dict):
        for name, item in value.items():
            _scan_for_tokens(item, key_path(path, name))
    elif isinstance(value, list):
        for index, item in enumerate(value):
            _scan_for_tokens(item, key_path(path, index))


def check_private(key: str | None, path: Path) -> None:
    """Refuse a file that group or others may read or write, naming it."""
    try:
        mode = path.stat().st_mode
    except OSError:
        return  # reading it reports the problem
    if mode & _SHARED_BITS:
        where = f"{key}: " if key else ""
        raise ConfigError(
            key,
            f"{where}{path} may be read or written by group or others; "
            "allow only its owner (chmod 600)",
        )


def _parse_file(path: Path) -> dict[str, Any]:
    check_private(None, path)
    try:
        raw = path.read_bytes()
    except OSError as error:
        reason = error.strerror or type(error).__name__
        raise ConfigError(
            None, f"cannot read the configuration file {path}: {reason}"
        ) from None
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError:
        raise ConfigError(None, f"the configuration file {path} is not UTF-8") from None
    try:
        return tomllib.loads(text)
    except tomllib.TOMLDecodeError as error:
        line = getattr(error, "lineno", None)
        if not isinstance(line, int):
            found = re.search(r"line (\d+)", str(error))
            line = int(found.group(1)) if found else 1
        raise ConfigError(
            None, f"the configuration file {path} is not valid TOML at line {line}"
        ) from None


def _actor(table: _Table, name: str) -> str:
    value = table.string(name, required=True)
    assert value is not None
    if not is_actor_name(value):
        raise ConfigError(
            table.key(name),
            f"{table.key(name)}: must be 1 to 100 characters on one line, without "
            "outer whitespace or control characters",
        )
    return value


def _boards(table: _Table) -> tuple[str, ...] | None:
    value = table.get("boards")
    if value is None:
        return None
    if not isinstance(value, list) or not 1 <= len(value) <= 100:
        raise ConfigError("boards", "boards: must be a list of 1 to 100 board keys")
    seen: set[str] = set()
    for index, key in enumerate(value):
        path = key_path("boards", index)
        if not isinstance(key, str) or _BOARD_KEY.fullmatch(key) is None:
            raise ConfigError(
                path, f"{path}: must be a board key ([a-z][a-z0-9]{{1,19}})"
            )
        if key in seen:
            raise ConfigError(path, f"{path}: named twice")
        seen.add(key)
    return tuple(value)


def _server(table: _Table, base: Path) -> Server:
    url = table.string("url")
    if url is None:
        url = "http://127.0.0.1:4100"
    if not _is_server_url(url):
        raise ConfigError(
            table.key("url"),
            f"{table.key('url')}: must be http:// or https://, a host and an optional "
            "port, with no path, query, fragment or user name",
        )
    token_file = table.path_value("token_file", base)
    table.refuse_unknown()
    return Server(url=url, token_file=token_file)


def _is_server_url(url: str) -> bool:
    found = _SERVER_URL.fullmatch(url)
    if found is None:
        return False
    port = found.group("port")
    return port is None or 1 <= int(port) <= 65_535


def _timing(table: _Table) -> Timing:
    values = {
        name: table.number(name, default, low, high)
        for name, (default, low, high) in _TIMING_RANGES.items()
    }
    table.refuse_unknown()
    timing = Timing(**values)
    if timing.retry_max < timing.retry_initial:
        key = table.key("retry_max")
        raise ConfigError(key, f"{key}: must be at least timing.retry_initial")
    if timing.kill_grace >= timing.stop_timeout:
        key = table.key("kill_grace")
        raise ConfigError(key, f"{key}: must be less than timing.stop_timeout")
    return timing


def _command(table: _Table) -> tuple[str, ...]:
    key = table.key("command")
    value = table.get("command")
    if value is None:
        raise ConfigError(key, f"{key}: required")
    if not isinstance(value, list) or not 1 <= len(value) <= 100:
        raise ConfigError(key, f"{key}: must be a list of 1 to 100 strings")
    for index, item in enumerate(value):
        path = key_path(key, index)
        if not isinstance(item, str) or len(item) > 4096 or "\x00" in item:
            raise ConfigError(
                path, f"{path}: must be a string of at most 4096 characters without NUL"
            )
        if index == 0 and item == "":
            raise ConfigError(path, f"{path}: the program must not be empty")
        problem = placeholder_error(item)
        if problem is not None:
            raise ConfigError(
                path,
                f"{path}: has {problem}; placeholders are "
                + ", ".join("{" + name + "}" for name in PLACEHOLDERS)
                + ", {{ and }}",
            )
    return tuple(value)


def _env(table: _Table) -> dict[str, str]:
    env_table = table.table("env")
    if len(env_table.data) > 100:
        raise ConfigError(env_table.path, f"{env_table.path}: at most 100 variables")
    env: dict[str, str] = {}
    for name in env_table.data:
        path = env_table.key(name)
        if _ENV_NAME.fullmatch(name) is None:
            raise ConfigError(path, f"{path}: not a variable name")
        if name.startswith("KABAN_"):
            raise ConfigError(
                path, f"{path}: names starting with KABAN_ are set by the dispatcher"
            )
        value = env_table.string(name)
        if value is None or len(value) > 4096 or "\x00" in value:
            raise ConfigError(
                path, f"{path}: must be a string of at most 4096 characters without NUL"
            )
        env[name] = value
    return env


def _inherit_env(table: _Table) -> tuple[str, ...]:
    key = table.key("inherit_env")
    value = table.get("inherit_env")
    if value is None:
        return ()
    if not isinstance(value, list) or len(value) > 100:
        raise ConfigError(key, f"{key}: must be a list of at most 100 variable names")
    for index, name in enumerate(value):
        path = key_path(key, index)
        if not isinstance(name, str) or _ENV_NAME.fullmatch(name) is None:
            raise ConfigError(path, f"{path}: not a variable name")
        if name.startswith("KABAN_"):
            raise ConfigError(
                path, f"{path}: names starting with KABAN_ are set by the dispatcher"
            )
    return tuple(value)


def _profile(name: str, table: _Table, actor: str, base: Path) -> Profile:
    if not is_profile_name(name):
        raise ConfigError(
            table.path,
            f"{table.path}: a profile name must be 1 to 100 characters on one line",
        )
    command = _command(table)
    reporter = _actor(table, "reporter")
    if reporter == actor:
        key = table.key("reporter")
        raise ConfigError(key, f"{key}: must differ from actor")
    reporter_token_file = table.path_value("reporter_token_file", base)
    workdir = table.path_value("workdir", base)
    timeout = table.number("timeout", 3600, 0.1, 604_800)
    max_parallel = table.integer("max_parallel", 1, 1, 64)
    output_limit = table.integer("output_limit", 1_048_576, 1024, 1_073_741_824)
    env = _env(table)
    inherit_env = _inherit_env(table)
    table.refuse_unknown()
    return Profile(
        name=name,
        command=command,
        reporter=reporter,
        reporter_token_file=reporter_token_file,
        workdir=workdir,
        timeout=timeout,
        max_parallel=max_parallel,
        output_limit=output_limit,
        env=env,
        inherit_env=inherit_env,
    )


def _profiles(table: _Table, actor: str, base: Path) -> dict[str, Profile]:
    profiles_table = table.table("profiles")
    if not 1 <= len(profiles_table.data) <= 50:
        raise ConfigError("profiles", "profiles: must hold 1 to 50 profiles")
    profiles: dict[str, Profile] = {}
    for name in profiles_table.data:
        profile_table = profiles_table.table(name)
        profiles[name] = _profile(name, profile_table, actor, base)
    return profiles


def _check_folders(settings: Settings) -> None:
    if not settings.skills_dir.is_dir():
        raise ConfigError(
            "skills_dir", f"skills_dir: {settings.skills_dir} is not an existing folder"
        )
    for profile in settings.profiles.values():
        if profile.workdir is not None and not profile.workdir.is_dir():
            key = f"profiles.{profile.name}.workdir"
            raise ConfigError(
                key, f"{key}: {profile.workdir} is not an existing folder"
            )


def _read_tokens(settings: Settings) -> Secrets:
    uses_token = settings.server.token_file is not None or any(
        profile.reporter_token_file is not None
        for profile in settings.profiles.values()
    )
    if uses_token:
        split = urlsplit(settings.server.url)
        if (
            split.scheme == "http"
            and (split.hostname or "").lower() not in _SAFE_HTTP_HOSTS
        ):
            raise ConfigError(
                "server.url",
                "server.url: tokens are sent over plain http:// only to 127.0.0.1 "
                "or localhost",
            )
    dispatcher_token = None
    if settings.server.token_file is not None:
        dispatcher_token = _token("server.token_file", settings.server.token_file)
    reporter_tokens: dict[str, str] = {}
    for profile in settings.profiles.values():
        if profile.reporter_token_file is None:
            continue
        key = f"profiles.{profile.name}.reporter_token_file"
        token = _token(key, profile.reporter_token_file)
        if token == dispatcher_token:
            raise ConfigError(key, f"{key}: holds the same token as server.token_file")
        reporter_tokens[profile.name] = token
    return Secrets(dispatcher_token=dispatcher_token, reporter_tokens=reporter_tokens)


def _token(key: str, path: Path) -> str:
    check_private(key, path)
    try:
        return read_token_file(path)
    except TokenFileError as error:
        raise ConfigError(key, f"{key}: {error}") from None


def load_config(path: Path) -> tuple[Settings, Secrets]:
    """Read and validate the configuration file; raise `ConfigError` on any error."""
    config_file = Path(os.path.abspath(path))
    data = _parse_file(config_file)
    _scan_for_tokens(data, "")
    base = config_file.parent
    top = _Table(data, "")
    actor = _actor(top, "actor")
    boards = _boards(top)
    state_dir = top.path_value("state_dir", base, "state")
    skills_dir = top.path_value("skills_dir", base, "skills")
    max_runs = top.integer("max_runs", 4, 1, 64)
    log_file = top.path_value("log_file", base)
    server = _server(top.table("server"), base)
    timing = _timing(top.table("timing"))
    profiles = _profiles(top, actor, base)
    top.refuse_unknown()
    assert state_dir is not None and skills_dir is not None
    settings = Settings(
        config_file=config_file,
        actor=actor,
        boards=boards,
        state_dir=state_dir,
        skills_dir=skills_dir,
        max_runs=max_runs,
        log_file=log_file,
        server=server,
        timing=timing,
        profiles=profiles,
    )
    _check_folders(settings)
    secrets = _read_tokens(settings)
    return settings, secrets


def prepare_state_dir(settings: Settings) -> None:
    """Create `state_dir` with mode 0700 when it is missing."""
    try:
        os.makedirs(settings.state_dir, mode=0o700, exist_ok=True)
        if not settings.state_dir.is_dir():
            raise NotADirectoryError(20, "Not a directory")
    except OSError as error:
        reason = error.strerror or type(error).__name__
        raise ConfigError(
            "state_dir", f"state_dir: cannot create {settings.state_dir}: {reason}"
        ) from None


def _path_text(path: Path | None) -> str | None:
    return None if path is None else str(path)


def settings_json(settings: Settings) -> dict[str, Any]:
    """The settings in effect, every default filled in, token files as paths."""
    return {
        "actor": settings.actor,
        "boards": None if settings.boards is None else list(settings.boards),
        "state_dir": str(settings.state_dir),
        "skills_dir": str(settings.skills_dir),
        "max_runs": settings.max_runs,
        "log_file": _path_text(settings.log_file),
        "server": {
            "url": settings.server.url,
            "token_file": _path_text(settings.server.token_file),
        },
        "timing": {name: getattr(settings.timing, name) for name in _TIMING_RANGES},
        "profiles": {
            name: {
                "command": list(profile.command),
                "reporter": profile.reporter,
                "reporter_token_file": _path_text(profile.reporter_token_file),
                "workdir": _path_text(profile.workdir),
                "timeout": profile.timeout,
                "max_parallel": profile.max_parallel,
                "output_limit": profile.output_limit,
                "env": dict.fromkeys(profile.env, "***"),
                "inherit_env": list(profile.inherit_env),
            }
            for name, profile in settings.profiles.items()
        },
    }
