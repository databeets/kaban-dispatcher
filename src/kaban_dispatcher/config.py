"""The configuration file: loading, strict validation and the settings in effect."""

import math
import os
import re
import tomllib
import unicodedata
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from kaban_dispatcher.tokens import (
    PrivateFileError,
    SecretRefError,
    TokenFileError,
    expand_user_path,
    holds_token,
    parse_secret_ref,
    read_private_file,
    read_token_file,
    resolve_secret_ref,
)

DEFAULT_CONFIG_FILE = "kaban-dispatcher.toml"
DEFAULT_SERVER_URL = "http://127.0.0.1:4180"
PLACEHOLDERS = ("board", "card", "run", "lane", "run_dir", "skill_file")
ADAPTERS = ("command", "claude", "antigravity", "opencode", "pi")
EFFORTS = ("low", "medium", "high", "xhigh", "max")
PI_EFFORTS = ("off", "minimal", "low", "medium", "high", "xhigh", "max")
PERMISSION_MODES = ("acceptEdits", "auto", "bypassPermissions", "dontAsk", "plan")
ANTIGRAVITY_MODES = ("accept-edits", "auto", "plan")
WORKTREE_CLEANUPS = ("on-done", "always", "never")
_MAX_BUDGET_USD = 100_000.0
_AGENT_ADAPTERS = ("claude", "antigravity", "opencode", "pi")
_SKIP_PERMISSIONS_ADAPTERS = ("antigravity", "opencode")
_ALLOWED_TOOLS_ADAPTERS = ("claude", "pi")
_AGENT_ONLY_KEYS = (
    "model",
    "effort",
    "repos_dir",
    "repos",
    "worktree",
    "base_branch",
    "cleanup_worktree",
)
_CLAUDE_ONLY_KEYS = (
    "permission_mode",
    "max_budget_usd",
)
_ANTIGRAVITY_ONLY_KEYS = (
    "mode",
    "sandbox",
)
_OPENCODE_ONLY_KEYS = (
    "agent",
    "server_url",
)
_PI_ONLY_KEYS = (
    "provider",
    "offline",
    "approve",
)
_DEFAULT_COMMANDS: dict[str, tuple[str, ...]] = {
    "claude": ("claude",),
    "antigravity": ("agy",),
    "opencode": ("opencode",),
    "pi": ("pi",),
}

_BOARD_KEY = re.compile(r"[a-z][a-z0-9]{1,19}")
_ENV_NAME = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")
_SERVER_URL = re.compile(
    r"https?://(?:\[[0-9A-Fa-f:.]+\]|[A-Za-z0-9](?:[A-Za-z0-9.-]*[A-Za-z0-9])?)"
    r"(?::(?P<port>[0-9]{1,5}))?/?"
)
# Plain http:// carries a token only to these hosts, as the Kaban client's rule says;
# `localhost` is reached at 127.0.0.1 and `[::1]` is refused like any other host.
_SAFE_HTTP_HOSTS = ("127.0.0.1", "localhost")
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
    monitor_interval: float = 30.0
    stall_threshold: float = 300.0


@dataclass(frozen=True)
class Server:
    url: str
    token_file: Path | None
    token_ref: str | None = None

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
    reporter_token_ref: str | None = None
    adapter: str = "command"
    model: str | None = None
    effort: str | None = None
    permission_mode: str | None = None
    allowed_tools: tuple[str, ...] = ()
    max_budget_usd: float | None = None
    repos_dir: Path | None = None
    repos: Mapping[str, Path] = field(default_factory=dict)
    worktree: bool = True
    base_branch: str | None = None
    cleanup_worktree: str = "on-done"
    mode: str | None = None
    sandbox: bool = False
    skip_permissions: bool = False
    agent: str | None = None
    server_url: str | None = None
    provider: str | None = None
    offline: bool = False
    approve: bool = False
    default_eta_seconds: float | None = None


@dataclass(frozen=True)
class Settings:
    config_file: Path
    actor: str
    boards: tuple[str, ...] | None
    state_dir: Path
    skills_dirs: tuple[Path, ...]
    max_runs: int
    log_file: Path | None
    server: Server
    timing: Timing
    profiles: Mapping[str, Profile]

    @property
    def config_dir(self) -> Path:
        return self.config_file.parent

    @property
    def skills_dir(self) -> Path:
        return self.skills_dirs[0]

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
    "monitor_interval": (30.0, 1.0, 3_600.0),
    "stall_threshold": (300.0, 10.0, 86_400.0),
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

    def __init__(
        self,
        data: Mapping[str, Any],
        path: str,
        env: Mapping[str, str] | None = None,
    ) -> None:
        self.data = data
        self.path = path
        self.env = env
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

    def boolean(self, name: str, default: bool) -> bool:
        value = self.get(name)
        if value is None:
            return default
        if not isinstance(value, bool):
            raise ConfigError(self.key(name), f"{self.key(name)}: must be a boolean")
        return value

    def choice(
        self, name: str, allowed: tuple[str, ...], default: str | None = None
    ) -> str | None:
        text = self.string(name)
        if text is None:
            return default
        if text not in allowed:
            opts = ", ".join(allowed)
            raise ConfigError(
                self.key(name), f"{self.key(name)}: must be one of {opts}"
            )
        return text

    def table(self, name: str) -> _Table:
        value = self.get(name)
        if value is None:
            value = {}
        if not isinstance(value, dict):
            raise ConfigError(self.key(name), f"{self.key(name)}: must be a table")
        return _Table(value, self.key(name), self.env)

    def path_value(
        self, name: str, base: Path, default: str | None = None
    ) -> Path | None:
        text = self.string(name)
        if text is None:
            text = default
        if text is None:
            return None
        return _resolve_path(self.key(name), text, base, self.env)


def _resolve_path(
    key: str, text: str, base: Path, env: Mapping[str, str] | None = None
) -> Path:
    if text == "" or "\x00" in text:
        raise ConfigError(key, f"{key}: must be a path")
    try:
        expanded = expand_user_path(text, env)
    except RuntimeError as error:
        raise ConfigError(key, f"{key}: {error}") from None
    return Path(os.path.abspath(base / expanded))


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


_MAX_CONFIG_BYTES = 16 * 1024 * 1024


def _parse_file(path: Path) -> dict[str, Any]:
    try:
        raw = read_private_file(path, _MAX_CONFIG_BYTES)
    except PrivateFileError as error:
        raise ConfigError(None, f"the configuration file: {error}") from None
    if len(raw) > _MAX_CONFIG_BYTES:
        raise ConfigError(None, f"the configuration file {path} is too large")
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


def _validate_secret_ref(key: str, raw: str | None) -> str | None:
    if raw is None:
        return None
    try:
        parse_secret_ref(raw)
    except SecretRefError as error:
        raise ConfigError(key, f"{key}: {error}") from None
    return raw


def _server(table: _Table, base: Path) -> Server:
    url = table.string("url")
    if url is None:
        url = DEFAULT_SERVER_URL
    if not _is_server_url(url):
        raise ConfigError(
            table.key("url"),
            f"{table.key('url')}: must be http:// or https://, a host and an optional "
            "port, with no path, query, fragment or user name",
        )
    token_file = table.path_value("token_file", base)
    raw_ref = table.string("token_ref")
    if token_file is not None and raw_ref is not None:
        key = table.key("token_ref")
        raise ConfigError(key, f"{key}: cannot be set together with token_file")
    token_ref = _validate_secret_ref(table.key("token_ref"), raw_ref)
    table.refuse_unknown()
    return Server(url=url, token_file=token_file, token_ref=token_ref)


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


def _command(
    table: _Table, *, default: tuple[str, ...] | None = None
) -> tuple[str, ...]:
    key = table.key("command")
    value = table.get("command")
    if value is None:
        if default is not None:
            return default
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


def _single_line(table: _Table, name: str, *, max_len: int = 200) -> str | None:
    value = table.string(name)
    if value is None:
        return None
    if (
        not 1 <= len(value) <= max_len
        or value != value.strip()
        or any(_is_control(char) for char in value)
    ):
        key = table.key(name)
        raise ConfigError(
            key,
            f"{key}: must be 1 to {max_len} characters on one line, without "
            "outer whitespace or control characters",
        )
    return value


def _allowed_tools(table: _Table) -> tuple[str, ...]:
    key = table.key("allowed_tools")
    value = table.get("allowed_tools")
    if value is None:
        return ()
    if not isinstance(value, list) or len(value) > 200:
        raise ConfigError(key, f"{key}: must be a list of at most 200 tool names")
    for index, item in enumerate(value):
        path = key_path(key, index)
        if (
            not isinstance(item, str)
            or not 1 <= len(item) <= 4096
            or "\x00" in item
            or any(_is_control(char) for char in item)
        ):
            raise ConfigError(
                path,
                f"{path}: must be a non-empty string of at most 4096 characters "
                "without control characters",
            )
    return tuple(value)


def _max_budget_usd(table: _Table) -> float | None:
    key = table.key("max_budget_usd")
    value = table.get("max_budget_usd")
    if value is None:
        return None
    if type(value) not in (int, float) or not math.isfinite(value):
        raise ConfigError(key, f"{key}: must be a finite number")
    budget = float(value)
    if not 0 < budget <= _MAX_BUDGET_USD:
        raise ConfigError(
            key, f"{key}: must be greater than 0 and at most {_MAX_BUDGET_USD:g}"
        )
    return budget


def _default_eta_seconds(table: _Table) -> float | None:
    key = table.key("default_eta_seconds")
    value = table.get("default_eta_seconds")
    if value is None:
        return None
    if type(value) not in (int, float) or not math.isfinite(value):
        raise ConfigError(key, f"{key}: must be a number")
    seconds = float(value)
    if not 10.0 <= seconds <= 604_800.0:
        raise ConfigError(key, f"{key}: must be from 10.0 to 604800.0")
    return seconds


def _repos(table: _Table, base: Path) -> dict[str, Path]:
    repos_table = table.table("repos")
    if len(repos_table.data) > 200:
        raise ConfigError(repos_table.path, f"{repos_table.path}: at most 200 repos")
    repos: dict[str, Path] = {}
    for repo_name in repos_table.data:
        path = repos_table.key(repo_name)
        if (
            not 1 <= len(repo_name) <= 200
            or "\x00" in repo_name
            or any(_is_control(char) for char in repo_name)
        ):
            raise ConfigError(path, f"{path}: invalid repo key")
        resolved = repos_table.path_value(repo_name, base)
        if resolved is None:
            raise ConfigError(path, f"{path}: must be a path")
        repos[repo_name] = resolved
    return repos


def _base_branch(table: _Table) -> str | None:
    branch = _single_line(table, "base_branch")
    if branch is not None and branch.startswith("-"):
        key = table.key("base_branch")
        raise ConfigError(key, f"{key}: must not start with '-'")
    return branch


def _agent(table: _Table) -> str | None:
    agent = _single_line(table, "agent")
    if agent is not None and agent.startswith("-"):
        key = table.key("agent")
        raise ConfigError(key, f"{key}: must not start with '-'")
    return agent


def _provider(table: _Table) -> str | None:
    provider = _single_line(table, "provider")
    if provider is not None and provider.startswith("-"):
        key = table.key("provider")
        raise ConfigError(key, f"{key}: must not start with '-'")
    return provider


def _opencode_server_url(table: _Table) -> str | None:
    url = table.string("server_url")
    if url is None:
        return None
    if not _is_server_url(url):
        key = table.key("server_url")
        raise ConfigError(
            key,
            f"{key}: must be http:// or https://, a host and an optional "
            "port, with no path, query, fragment or user name",
        )
    return url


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
    adapter = table.choice("adapter", ADAPTERS, default="command")
    assert adapter is not None
    default_cmd = _DEFAULT_COMMANDS.get(adapter)
    command = _command(table, default=default_cmd)
    reporter = _actor(table, "reporter")
    if reporter == actor:
        key = table.key("reporter")
        raise ConfigError(key, f"{key}: must differ from actor")
    reporter_token_file = table.path_value("reporter_token_file", base)
    raw_reporter_ref = table.string("reporter_token_ref")
    if reporter_token_file is not None and raw_reporter_ref is not None:
        key = table.key("reporter_token_ref")
        raise ConfigError(
            key, f"{key}: cannot be set together with reporter_token_file"
        )
    reporter_token_ref = _validate_secret_ref(
        table.key("reporter_token_ref"), raw_reporter_ref
    )
    workdir = table.path_value("workdir", base)
    timeout = table.number("timeout", 3600, 0.1, 604_800)
    max_parallel = table.integer("max_parallel", 1, 1, 64)
    output_limit = table.integer("output_limit", 1_048_576, 1024, 1_073_741_824)
    default_eta_seconds = _default_eta_seconds(table)
    env = _env(table)
    inherit_env = _inherit_env(table)
    if adapter in _AGENT_ADAPTERS:
        model = _single_line(table, "model")
        effort = table.choice("effort", PI_EFFORTS if adapter == "pi" else EFFORTS)
        repos_dir = table.path_value("repos_dir", base)
        repos = _repos(table, base)
        worktree = table.boolean("worktree", True)
        base_branch = _base_branch(table)
        cleanup_worktree = table.choice(
            "cleanup_worktree", WORKTREE_CLEANUPS, default="on-done"
        )
        assert cleanup_worktree is not None
    else:
        for agent_key in _AGENT_ONLY_KEYS:
            if table.has(agent_key):
                key = table.key(agent_key)
                raise ConfigError(
                    key,
                    f"{key}: only supported when adapter is 'claude', "
                    "'antigravity', 'opencode', or 'pi'",
                )
        model = None
        effort = None
        repos_dir = None
        repos = {}
        worktree = True
        base_branch = None
        cleanup_worktree = "on-done"
    if adapter == "claude":
        permission_mode = table.choice("permission_mode", PERMISSION_MODES)
        max_budget_usd = _max_budget_usd(table)
    else:
        for claude_key in _CLAUDE_ONLY_KEYS:
            if table.has(claude_key):
                key = table.key(claude_key)
                raise ConfigError(
                    key, f"{key}: only supported when adapter is 'claude'"
                )
        permission_mode = None
        max_budget_usd = None
    if adapter in _ALLOWED_TOOLS_ADAPTERS:
        allowed_tools = _allowed_tools(table)
    else:
        if table.has("allowed_tools"):
            key = table.key("allowed_tools")
            raise ConfigError(
                key,
                f"{key}: only supported when adapter is 'claude' or 'pi'",
            )
        allowed_tools = ()
    if adapter == "antigravity":
        mode = table.choice("mode", ANTIGRAVITY_MODES)
        sandbox = table.boolean("sandbox", False)
    else:
        for agy_key in _ANTIGRAVITY_ONLY_KEYS:
            if table.has(agy_key):
                key = table.key(agy_key)
                raise ConfigError(
                    key, f"{key}: only supported when adapter is 'antigravity'"
                )
        mode = None
        sandbox = False
    if adapter in _SKIP_PERMISSIONS_ADAPTERS:
        skip_permissions = table.boolean("skip_permissions", False)
    else:
        if table.has("skip_permissions"):
            key = table.key("skip_permissions")
            raise ConfigError(
                key,
                f"{key}: only supported when adapter is 'antigravity' or 'opencode'",
            )
        skip_permissions = False
    if adapter == "opencode":
        agent = _agent(table)
        server_url = _opencode_server_url(table)
    else:
        for opencode_key in _OPENCODE_ONLY_KEYS:
            if table.has(opencode_key):
                key = table.key(opencode_key)
                raise ConfigError(
                    key, f"{key}: only supported when adapter is 'opencode'"
                )
        agent = None
        server_url = None
    if adapter == "pi":
        provider = _provider(table)
        if provider is not None and model is None:
            key = table.key("provider")
            raise ConfigError(key, f"{key}: requires model to be set")
        offline = table.boolean("offline", False)
        approve = table.boolean("approve", False)
    else:
        for pi_key in _PI_ONLY_KEYS:
            if table.has(pi_key):
                key = table.key(pi_key)
                raise ConfigError(key, f"{key}: only supported when adapter is 'pi'")
        provider = None
        offline = False
        approve = False
    table.refuse_unknown()
    return Profile(
        name=name,
        command=command,
        reporter=reporter,
        reporter_token_file=reporter_token_file,
        reporter_token_ref=reporter_token_ref,
        workdir=workdir,
        timeout=timeout,
        max_parallel=max_parallel,
        output_limit=output_limit,
        env=env,
        inherit_env=inherit_env,
        adapter=adapter,
        model=model,
        effort=effort,
        permission_mode=permission_mode,
        allowed_tools=allowed_tools,
        max_budget_usd=max_budget_usd,
        repos_dir=repos_dir,
        repos=repos,
        worktree=worktree,
        base_branch=base_branch,
        cleanup_worktree=cleanup_worktree,
        mode=mode,
        sandbox=sandbox,
        skip_permissions=skip_permissions,
        agent=agent,
        server_url=server_url,
        provider=provider,
        offline=offline,
        approve=approve,
        default_eta_seconds=default_eta_seconds,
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


def _skills_dirs(table: _Table, base: Path) -> tuple[tuple[Path, ...], bool]:
    has_single = table.has("skills_dir")
    has_multi = table.has("skills_dirs")
    if has_single and has_multi:
        table.get("skills_dir")
        table.get("skills_dirs")
        raise ConfigError(
            "skills_dirs",
            "skills_dirs: cannot be set together with skills_dir",
        )
    if has_multi:
        table.get("skills_dir")
        raw = table.get("skills_dirs")
        if not isinstance(raw, list) or not 1 <= len(raw) <= 100:
            raise ConfigError(
                "skills_dirs", "skills_dirs: must be a list of 1 to 100 paths"
            )
        dirs: list[Path] = []
        for index, item in enumerate(raw):
            item_key = key_path("skills_dirs", index)
            if not isinstance(item, str):
                raise ConfigError(item_key, f"{item_key}: must be a string")
            dirs.append(_resolve_path(item_key, item, base, table.env))
        return tuple(dirs), True
    table.get("skills_dirs")
    skills_dir = table.path_value("skills_dir", base, "skills")
    assert skills_dir is not None
    return (skills_dir,), False


def _check_folders(settings: Settings, *, used_skills_dirs: bool = False) -> None:
    for index, directory in enumerate(settings.skills_dirs):
        if not directory.is_dir():
            key = key_path("skills_dirs", index) if used_skills_dirs else "skills_dir"
            raise ConfigError(key, f"{key}: {directory} is not an existing folder")
    for profile in settings.profiles.values():
        if profile.workdir is not None and not profile.workdir.is_dir():
            key = f"profiles.{profile.name}.workdir"
            raise ConfigError(
                key, f"{key}: {profile.workdir} is not an existing folder"
            )
        if profile.repos_dir is not None and not profile.repos_dir.is_dir():
            key = f"profiles.{profile.name}.repos_dir"
            raise ConfigError(
                key, f"{key}: {profile.repos_dir} is not an existing folder"
            )
        for repo_name, repo_path in profile.repos.items():
            if not repo_path.is_dir():
                key = f"profiles.{profile.name}.repos.{repo_name}"
                raise ConfigError(key, f"{key}: {repo_path} is not an existing folder")


def databeets_config_dir(env: Mapping[str, str] | None = None) -> Path | None:
    """Databeets shared config directory from `$XDG_CONFIG_HOME` or `$HOME`."""
    environ = os.environ if env is None else env
    xdg_config_home = environ.get("XDG_CONFIG_HOME")
    if xdg_config_home:
        return expand_user_path(xdg_config_home, environ) / "databeets"
    home = environ.get("HOME")
    if home:
        return Path(home) / ".config" / "databeets"
    return None


def _shared_url_from_mapping(shared: Mapping[str, Any]) -> Any:
    if "url" in shared:
        return shared["url"]
    client = shared.get("client")
    if isinstance(client, Mapping) and "url" in client:
        return client["url"]
    return None


def _read_shared_config(path: Path) -> dict[str, Any] | None:
    try:
        if not path.is_file():
            return None
        raw = path.read_bytes()
        if len(raw) > _MAX_CONFIG_BYTES:
            return None
        parsed = tomllib.loads(raw.decode("utf-8"))
    except OSError, UnicodeDecodeError, tomllib.TOMLDecodeError:
        return None
    return parsed if isinstance(parsed, dict) else None


def has_dispatcher_table(path: Path) -> bool:
    """Whether `path` is a readable TOML file with a `[dispatcher]` table."""
    parsed = _read_shared_config(path)
    return parsed is not None and isinstance(parsed.get("dispatcher"), dict)


def _apply_default_server_url(data: dict[str, Any], default_url: Any) -> dict[str, Any]:
    server_val = data.get("server")
    if server_val is None:
        updated = dict(data)
        updated["server"] = {"url": default_url}
        return updated
    if isinstance(server_val, dict) and "url" not in server_val:
        updated = dict(data)
        updated["server"] = {"url": default_url, **server_val}
        return updated
    return data


def _inherited_url_for_dedicated(config_file: Path, environ: Mapping[str, str]) -> Any:
    candidates: list[Path] = []
    explicit_shared = environ.get("DATABEETS_CONFIG")
    if explicit_shared:
        candidates.append(expand_user_path(explicit_shared, environ))
    if config_file.name != "config.toml":
        candidates.append(config_file.parent / "config.toml")
    config_dir = databeets_config_dir(environ)
    if config_dir is not None:
        candidates.append(config_dir / "config.toml")

    seen: set[Path] = set()
    for candidate in candidates:
        resolved = Path(os.path.abspath(candidate))
        if resolved == config_file or resolved in seen:
            continue
        seen.add(resolved)
        shared = _read_shared_config(resolved)
        if shared is not None:
            found = _shared_url_from_mapping(shared)
            if found is not None:
                return found
    return None


def _prepare_dispatcher_data(
    data: dict[str, Any], config_file: Path, environ: Mapping[str, str]
) -> dict[str, Any]:
    if "dispatcher" in data:
        dispatcher_section = data["dispatcher"]
        if isinstance(dispatcher_section, dict):
            extracted = dict(dispatcher_section)
            inherited_url = _shared_url_from_mapping(data)
            if inherited_url is not None:
                extracted = _apply_default_server_url(extracted, inherited_url)
            if (
                "skills" in data
                and data["skills"] is not None
                and "skills_dir" not in extracted
                and "skills_dirs" not in extracted
            ):
                extracted["skills_dirs"] = data["skills"]
            return extracted
        if config_file.name == "config.toml":
            raise ConfigError("dispatcher", "dispatcher: must be a table")

    server_val = data.get("server")
    if server_val is None or (isinstance(server_val, dict) and "url" not in server_val):
        inherited_url = _inherited_url_for_dedicated(config_file, environ)
        if inherited_url is not None:
            return _apply_default_server_url(data, inherited_url)
    return data


def _read_tokens(
    settings: Settings, *, env: Mapping[str, str] | None = None
) -> Secrets:
    uses_token = (
        settings.server.token_file is not None
        or settings.server.token_ref is not None
        or any(
            profile.reporter_token_file is not None
            or profile.reporter_token_ref is not None
            for profile in settings.profiles.values()
        )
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
    dispatcher_token: str | None = None
    dispatcher_source = "server.token_file"
    if settings.server.token_file is not None:
        dispatcher_token = _token("server.token_file", settings.server.token_file)
    elif settings.server.token_ref is not None:
        dispatcher_source = "server.token_ref"
        dispatcher_token = _token_ref(
            "server.token_ref",
            settings.server.token_ref,
            settings.config_dir,
            env=env,
        )
    reporter_tokens: dict[str, str] = {}
    for profile in settings.profiles.values():
        if profile.reporter_token_file is not None:
            key = f"profiles.{profile.name}.reporter_token_file"
            token = _token(key, profile.reporter_token_file)
        elif profile.reporter_token_ref is not None:
            key = f"profiles.{profile.name}.reporter_token_ref"
            token = _token_ref(
                key,
                profile.reporter_token_ref,
                settings.config_dir,
                env=env,
            )
        else:
            continue
        if token == dispatcher_token:
            raise ConfigError(
                key, f"{key}: holds the same token as {dispatcher_source}"
            )
        reporter_tokens[profile.name] = token
    return Secrets(dispatcher_token=dispatcher_token, reporter_tokens=reporter_tokens)


def _token(key: str, path: Path) -> str:
    try:
        return read_token_file(path)
    except TokenFileError as error:
        raise ConfigError(key, f"{key}: {error}") from None


def _token_ref(
    key: str,
    ref: str,
    base: Path,
    *,
    env: Mapping[str, str] | None = None,
) -> str:
    try:
        return resolve_secret_ref(ref, base=base, env=env)
    except SecretRefError as error:
        raise ConfigError(key, f"{key}: {error}") from None


def load_config(
    path: Path, *, env: Mapping[str, str] | None = None
) -> tuple[Settings, Secrets]:
    """Read and validate the configuration file; raise `ConfigError` on any error."""
    environ = os.environ if env is None else env
    config_file = Path(os.path.abspath(path))
    raw_data = _parse_file(config_file)
    _scan_for_tokens(raw_data, "")
    data = _prepare_dispatcher_data(raw_data, config_file, environ)
    base = config_file.parent
    top = _Table(data, "", environ)
    actor = _actor(top, "actor")
    boards = _boards(top)
    state_dir = top.path_value("state_dir", base, "state")
    skills_dirs, used_skills_dirs = _skills_dirs(top, base)
    max_runs = top.integer("max_runs", 4, 1, 64)
    log_file = top.path_value("log_file", base)
    server = _server(top.table("server"), base)
    timing = _timing(top.table("timing"))
    profiles = _profiles(top, actor, base)
    top.refuse_unknown()
    assert state_dir is not None
    settings = Settings(
        config_file=config_file,
        actor=actor,
        boards=boards,
        state_dir=state_dir,
        skills_dirs=skills_dirs,
        max_runs=max_runs,
        log_file=log_file,
        server=server,
        timing=timing,
        profiles=profiles,
    )
    _check_folders(settings, used_skills_dirs=used_skills_dirs)
    secrets = _read_tokens(settings, env=environ)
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


def _profile_json(profile: Profile) -> dict[str, Any]:
    data: dict[str, Any] = {
        "command": list(profile.command),
        "reporter": profile.reporter,
        "reporter_token_file": _path_text(profile.reporter_token_file),
        "workdir": _path_text(profile.workdir),
        "timeout": profile.timeout,
        "max_parallel": profile.max_parallel,
        "output_limit": profile.output_limit,
        "default_eta_seconds": profile.default_eta_seconds,
        "env": dict.fromkeys(profile.env, "***"),
        "inherit_env": list(profile.inherit_env),
    }
    if profile.reporter_token_ref is not None:
        data["reporter_token_ref"] = profile.reporter_token_ref
    if profile.adapter == "claude":
        data.update(
            {
                "adapter": profile.adapter,
                "model": profile.model,
                "effort": profile.effort,
                "permission_mode": profile.permission_mode,
                "allowed_tools": list(profile.allowed_tools),
                "max_budget_usd": profile.max_budget_usd,
                "repos_dir": _path_text(profile.repos_dir),
                "repos": {key: str(path) for key, path in profile.repos.items()},
                "worktree": profile.worktree,
                "base_branch": profile.base_branch,
                "cleanup_worktree": profile.cleanup_worktree,
            }
        )
    elif profile.adapter == "antigravity":
        data.update(
            {
                "adapter": profile.adapter,
                "model": profile.model,
                "effort": profile.effort,
                "mode": profile.mode,
                "sandbox": profile.sandbox,
                "skip_permissions": profile.skip_permissions,
                "repos_dir": _path_text(profile.repos_dir),
                "repos": {key: str(path) for key, path in profile.repos.items()},
                "worktree": profile.worktree,
                "base_branch": profile.base_branch,
                "cleanup_worktree": profile.cleanup_worktree,
            }
        )
    elif profile.adapter == "opencode":
        data.update(
            {
                "adapter": profile.adapter,
                "model": profile.model,
                "effort": profile.effort,
                "agent": profile.agent,
                "skip_permissions": profile.skip_permissions,
                "server_url": profile.server_url,
                "repos_dir": _path_text(profile.repos_dir),
                "repos": {key: str(path) for key, path in profile.repos.items()},
                "worktree": profile.worktree,
                "base_branch": profile.base_branch,
                "cleanup_worktree": profile.cleanup_worktree,
            }
        )
    elif profile.adapter == "pi":
        data.update(
            {
                "adapter": profile.adapter,
                "provider": profile.provider,
                "model": profile.model,
                "effort": profile.effort,
                "allowed_tools": list(profile.allowed_tools),
                "offline": profile.offline,
                "approve": profile.approve,
                "repos_dir": _path_text(profile.repos_dir),
                "repos": {key: str(path) for key, path in profile.repos.items()},
                "worktree": profile.worktree,
                "base_branch": profile.base_branch,
                "cleanup_worktree": profile.cleanup_worktree,
            }
        )
    return data


def settings_json(settings: Settings) -> dict[str, Any]:
    """The settings in effect, every default filled in, token files as paths."""
    server_json: dict[str, Any] = {
        "url": settings.server.url,
        "token_file": _path_text(settings.server.token_file),
    }
    if settings.server.token_ref is not None:
        server_json["token_ref"] = settings.server.token_ref
    return {
        "actor": settings.actor,
        "boards": None if settings.boards is None else list(settings.boards),
        "state_dir": str(settings.state_dir),
        "skills_dir": str(settings.skills_dir),
        "skills_dirs": [str(path) for path in settings.skills_dirs],
        "max_runs": settings.max_runs,
        "log_file": _path_text(settings.log_file),
        "server": server_json,
        "timing": {name: getattr(settings.timing, name) for name in _TIMING_RANGES},
        "profiles": {
            name: _profile_json(profile) for name, profile in settings.profiles.items()
        },
    }
