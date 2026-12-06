"""The configuration file: keys, defaults, ranges, key paths, paths and tokens."""

import os
import stat
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

from kaban_dispatcher.config import (
    ConfigError,
    load_config,
    prepare_state_dir,
    settings_json,
)
from tests.conftest import make_token, toml_text

TIMING = {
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


def base(**top: Any) -> dict[str, Any]:
    profile: dict[str, Any] = {
        "command": [sys.executable, "{card}", "{run}"],
        "reporter": "agent:stand-in",
    }
    data: dict[str, Any] = {"actor": "dispatcher", "profiles": {"stand-in": profile}}
    data.update(top)
    return data


def write(folder: Path, data: dict[str, Any], name: str = "dispatcher.toml") -> Path:
    (folder / "skills").mkdir(exist_ok=True)
    path = folder / name
    path.write_text(toml_text(data))
    return path


def refused(folder: Path, data: dict[str, Any] | str) -> ConfigError:
    if isinstance(data, str):
        (folder / "skills").mkdir(exist_ok=True)
        path = folder / "dispatcher.toml"
        path.write_text(data)
    else:
        path = write(folder, data)
    with pytest.raises(ConfigError) as caught:
        load_config(path)
    return caught.value


def profile_with(**keys: Any) -> dict[str, Any]:
    data = base()
    data["profiles"]["stand-in"].update(keys)
    return data


# -- the file -----------------------------------------------------------------


def test_missing_file_names_its_path(tmp_path: Path) -> None:
    with pytest.raises(ConfigError) as caught:
        load_config(tmp_path / "missing.toml")
    assert str(tmp_path / "missing.toml") in caught.value.message


def test_invalid_toml_names_the_line(tmp_path: Path) -> None:
    error = refused(tmp_path, 'actor = "a"\n# two\nactor = \n')
    assert "line 3" in error.message
    assert str(tmp_path / "dispatcher.toml") in error.message


def test_not_utf8(tmp_path: Path) -> None:
    path = tmp_path / "dispatcher.toml"
    path.write_bytes(b'actor = "\xff"\n')
    with pytest.raises(ConfigError) as caught:
        load_config(path)
    assert "UTF-8" in caught.value.message


# -- top level, server, timing --------------------------------------------------


def test_defaults(tmp_path: Path) -> None:
    settings, secrets = load_config(write(tmp_path, base()))
    assert settings.boards is None
    assert settings.state_dir == tmp_path / "state"
    assert settings.skills_dir == tmp_path / "skills"
    assert settings.skills_dirs == (tmp_path / "skills",)
    assert settings.max_runs == 4
    assert settings.log_file is None
    assert settings.server.url == "http://127.0.0.1:4180"
    assert settings.server.token_file is None
    assert settings.server.token_ref is None
    for name, (default, _low, _high) in TIMING.items():
        assert getattr(settings.timing, name) == default
    profile = settings.profiles["stand-in"]
    assert (profile.timeout, profile.max_parallel, profile.output_limit) == (
        3600,
        1,
        1_048_576,
    )
    assert profile.workdir is None and profile.reporter_token_file is None
    assert profile.reporter_token_ref is None
    assert dict(profile.env) == {}
    assert secrets.dispatcher_token is None


@pytest.mark.parametrize(
    ("data", "key"),
    [
        ({"actor": None}, "actor"),
        ({"actor": "dis\npatcher"}, "actor"),
        ({"actor": " dispatcher"}, "actor"),
        ({"actor": "x" * 101}, "actor"),
        ({"actor": 7}, "actor"),
        ({"max_runs": 0}, "max_runs"),
        ({"max_runs": 65}, "max_runs"),
        ({"max_runs": 2.0}, "max_runs"),
        ({"max_runs": True}, "max_runs"),
        ({"boards": ["build", "Spare"]}, "boards[1]"),
        ({"boards": ["build", "build"]}, "boards[1]"),
        ({"boards": []}, "boards"),
        ({"boards": "build"}, "boards"),
        ({"state_dir": 3}, "state_dir"),
        ({"skills_dir": ""}, "skills_dir"),
        ({"log_file": False}, "log_file"),
        ({"server": {"url": "http://127.0.0.1:4100/api/v1"}}, "server.url"),
        ({"server": {"url": "http://127.0.0.1:4100?x=1"}}, "server.url"),
        ({"server": {"url": "http://user@127.0.0.1:4100"}}, "server.url"),
        ({"server": {"url": "ftp://127.0.0.1"}}, "server.url"),
        ({"server": {"url": "http://127.0.0.1:99999"}}, "server.url"),
        ({"server": {"url": 4100}}, "server.url"),
        ({"timing": {"sweep_interval": True}}, "timing.sweep_interval"),
        ({"timing": {"sweep_interval": "30"}}, "timing.sweep_interval"),
        ({"timing": {"retry_initial": 2, "retry_max": 1}}, "timing.retry_max"),
        ({"timing": {"kill_grace": 20, "stop_timeout": 10}}, "timing.kill_grace"),
        ({"timing": {"kill_grace": 10, "stop_timeout": 10}}, "timing.kill_grace"),
        ({"server": "x"}, "server"),
    ],
)
def test_top_level_errors(tmp_path: Path, data: dict[str, Any], key: str) -> None:
    config = base(**data)
    if data.get("actor", "") is None:
        del config["actor"]
    error = refused(tmp_path, config)
    assert error.key == key
    assert key in error.message


# Other timings that let each one reach the ends of its range.
ROOM: dict[str, dict[str, float]] = {
    "kill_grace": {"stop_timeout": 3600},
    "stop_timeout": {"kill_grace": 0.5},
    "retry_initial": {"retry_max": 3600},
    "retry_max": {"retry_initial": 0.05},
}


@pytest.mark.parametrize("name", sorted(TIMING))
def test_timing_ranges(tmp_path: Path, name: str) -> None:
    _default, low, high = TIMING[name]
    for value, ok in (
        (low, True),
        (high, True),
        (low - 0.01, False),
        (high + 1, False),
    ):
        path = write(tmp_path, base(timing={name: value, **ROOM.get(name, {})}))
        if ok:
            settings, _ = load_config(path)
            assert getattr(settings.timing, name) == value
        else:
            with pytest.raises(ConfigError) as caught:
                load_config(path)
            assert caught.value.key == f"timing.{name}"


def test_decimal_timings(tmp_path: Path) -> None:
    settings, _ = load_config(write(tmp_path, base(timing={"sweep_interval": 0.5})))
    assert settings.timing.sweep_interval == 0.5


def test_unknown_keys_warn_instead_of_crashing(tmp_path: Path) -> None:
    data = profile_with(comand=["S"])
    data["judge"] = "on"
    data["server"] = {"port": 1}
    data["timing"] = {"jitter": 1}
    settings, _ = load_config(write(tmp_path, data))
    assert settings.warnings == (
        "server.port: unknown key",
        "timing.jitter: unknown key",
        "profiles.stand-in.comand: unknown key",
        "judge: unknown key",
    )


@pytest.mark.parametrize("value", [10.0, 360, 604_800.0])
def test_default_eta_seconds_valid(tmp_path: Path, value: float) -> None:
    settings, _ = load_config(write(tmp_path, profile_with(default_eta_seconds=value)))
    assert settings.profiles["stand-in"].default_eta_seconds == float(value)


@pytest.mark.parametrize("value", [9.9, 604_801, 0, -5, True, "60"])
def test_default_eta_seconds_invalid(tmp_path: Path, value: Any) -> None:
    error = refused(tmp_path, profile_with(default_eta_seconds=value))
    assert error.key == "profiles.stand-in.default_eta_seconds"


# -- profiles -----------------------------------------------------------------


@pytest.mark.parametrize(
    ("keys", "key"),
    [
        ({"command": ["S", "{cardid}"]}, "profiles.stand-in.command[1]"),
        ({"command": ["S", "{card"]}, "profiles.stand-in.command[1]"),
        ({"command": ["S", "card}"]}, "profiles.stand-in.command[1]"),
        ({"command": ["S", "{}"]}, "profiles.stand-in.command[1]"),
        ({"command": "S {card}"}, "profiles.stand-in.command"),
        ({"command": []}, "profiles.stand-in.command"),
        ({"command": ["S"] * 101}, "profiles.stand-in.command"),
        ({"command": [""]}, "profiles.stand-in.command[0]"),
        ({"command": ["S", "a\u0000b"]}, "profiles.stand-in.command[1]"),
        ({"command": ["S", "x" * 4097]}, "profiles.stand-in.command[1]"),
        ({"command": ["S", 3]}, "profiles.stand-in.command[1]"),
        ({"reporter": "a\tb"}, "profiles.stand-in.reporter"),
        ({"timeout": 0.05}, "profiles.stand-in.timeout"),
        ({"timeout": 604_801}, "profiles.stand-in.timeout"),
        ({"max_parallel": 0}, "profiles.stand-in.max_parallel"),
        ({"max_parallel": 65}, "profiles.stand-in.max_parallel"),
        ({"output_limit": 100}, "profiles.stand-in.output_limit"),
        ({"output_limit": 1_073_741_825}, "profiles.stand-in.output_limit"),
        ({"env": {"KABAN_ACTOR": "owner"}}, "profiles.stand-in.env.KABAN_ACTOR"),
        ({"env": {"KABAN_NO_CONFIG": "0"}}, "profiles.stand-in.env.KABAN_NO_CONFIG"),
        ({"env": {"1BAD": "x"}}, "profiles.stand-in.env.1BAD"),
        ({"env": {"GOOD": 1}}, "profiles.stand-in.env.GOOD"),
        ({"env": {"GOOD": "a\u0000"}}, "profiles.stand-in.env.GOOD"),
        ({"env": "x"}, "profiles.stand-in.env"),
        ({"workdir": "nowhere"}, "profiles.stand-in.workdir"),
    ],
)
def test_profile_errors(tmp_path: Path, keys: dict[str, Any], key: str) -> None:
    data = profile_with(**keys)
    if keys.get("reporter", "") is None:
        del data["profiles"]["stand-in"]["reporter"]
    error = refused(tmp_path, data)
    assert error.key == key
    assert key in error.message


def test_placeholders_and_braces_accepted(tmp_path: Path) -> None:
    command = [sys.executable, "{board}", "--card={card}", "{run}", "{lane}"]
    command += ["{run_dir}", "{skill_file}", "{{card}}", "}}{{"]
    settings, _ = load_config(write(tmp_path, profile_with(command=command)))
    assert settings.profiles["stand-in"].command == tuple(command)


def test_no_profile(tmp_path: Path) -> None:
    data = base()
    del data["profiles"]
    assert refused(tmp_path, data).key == "profiles"


def test_profile_name_with_a_line_break(tmp_path: Path) -> None:
    data = base()
    data["profiles"] = {"a\nb": data["profiles"]["stand-in"]}
    assert refused(tmp_path, data).key == "profiles.a\nb"


def test_too_many_profiles(tmp_path: Path) -> None:
    data = base()
    one = data["profiles"]["stand-in"]
    data["profiles"] = {f"p{i}": dict(one) for i in range(51)}
    assert refused(tmp_path, data).key == "profiles"


# -- paths --------------------------------------------------------------------


def test_relative_and_absolute_paths(tmp_path: Path) -> None:
    folder = tmp_path / "F"
    folder.mkdir()
    (folder / "work").mkdir()
    elsewhere = tmp_path / "elsewhere"
    (elsewhere / "skills").mkdir(parents=True)
    (elsewhere / "work").mkdir()
    relative = profile_with(workdir="work", reporter_token_file="r.token")
    relative.update(state_dir="st", skills_dir="skills", log_file="d.log")
    relative["server"] = {"token_file": "d.token"}
    (folder / "d.token").write_text(make_token())
    (folder / "r.token").write_text(make_token())
    settings, _ = load_config(write(folder, relative))
    assert settings.state_dir == folder / "st"
    assert settings.skills_dir == folder / "skills"
    assert settings.log_file == folder / "d.log"
    assert settings.server.token_file == folder / "d.token"
    assert settings.profiles["stand-in"].workdir == folder / "work"
    assert settings.profiles["stand-in"].reporter_token_file == folder / "r.token"
    (elsewhere / "d.token").write_text(make_token())
    (elsewhere / "r.token").write_text(make_token())
    absolute = profile_with(
        workdir=str(elsewhere / "work"),
        reporter_token_file=str(elsewhere / "r.token"),
    )
    absolute["server"] = {"token_file": str(elsewhere / "d.token")}
    absolute.update(
        state_dir=str(elsewhere / "st"),
        skills_dir=str(elsewhere / "skills"),
        log_file=str(elsewhere / "d.log"),
    )
    settings, _ = load_config(write(folder, absolute))
    assert settings.state_dir == elsewhere / "st"
    assert settings.skills_dir == elsewhere / "skills"
    assert settings.log_file == elsewhere / "d.log"
    assert settings.profiles["stand-in"].workdir == elsewhere / "work"
    assert settings.server.token_file == elsewhere / "d.token"
    assert settings.profiles["stand-in"].reporter_token_file == elsewhere / "r.token"


def test_paths_follow_the_file_not_the_working_directory(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    folder = tmp_path / "F"
    folder.mkdir()
    other = tmp_path / "G"
    other.mkdir()
    path = write(folder, base())
    monkeypatch.chdir(other)
    settings, _ = load_config(Path(os.path.relpath(path, other)))
    assert settings.state_dir == folder / "state"


def test_skills_folder_missing(tmp_path: Path) -> None:
    assert refused(tmp_path, base(skills_dir="nowhere")).key == "skills_dir"


def test_skills_dirs_valid_and_tilde_expansion(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake_home = tmp_path / "home"
    (fake_home / "work-skills").mkdir(parents=True)
    folder = tmp_path / "cfg"
    folder.mkdir()
    (folder / "local-skills").mkdir()
    elsewhere = tmp_path / "shared" / "skills"
    elsewhere.mkdir(parents=True)
    monkeypatch.setenv("HOME", str(fake_home))

    settings, _ = load_config(
        write(
            folder,
            base(skills_dirs=["~/work-skills", "local-skills", str(elsewhere)]),
        )
    )
    expected_dirs = (
        fake_home / "work-skills",
        folder / "local-skills",
        elsewhere,
    )
    assert settings.skills_dirs == expected_dirs
    assert settings.skills_dir == fake_home / "work-skills"
    serialized = settings_json(settings)
    assert serialized["skills_dir"] == str(fake_home / "work-skills")
    assert serialized["skills_dirs"] == [str(p) for p in expected_dirs]

    # Single skills_dir also expands leading ~.
    single, _ = load_config(write(folder, base(skills_dir="~/work-skills")))
    assert single.skills_dir == fake_home / "work-skills"
    assert single.skills_dirs == (fake_home / "work-skills",)


def test_tilde_expansion_for_state_dir_and_log_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake_home = tmp_path / "home"
    (fake_home / ".config" / "databeets" / "skills").mkdir(parents=True)
    monkeypatch.setenv("HOME", str(fake_home))
    cfg = write(
        tmp_path,
        base(
            skills_dirs=["~/.config/databeets/skills"],
            state_dir="~/.local/share/databeets/dispatcher",
            log_file="~/.local/state/databeets/logs/kaban-dispatcher.log",
        ),
    )
    settings, _ = load_config(cfg)
    assert settings.skills_dirs == (fake_home / ".config" / "databeets" / "skills",)
    assert (
        settings.state_dir
        == fake_home / ".local" / "share" / "databeets" / "dispatcher"
    )
    assert (
        settings.log_file
        == fake_home
        / ".local"
        / "state"
        / "databeets"
        / "logs"
        / "kaban-dispatcher.log"
    )


def test_skills_dir_and_skills_dirs_both_set_refused(tmp_path: Path) -> None:
    (tmp_path / "other").mkdir()
    error = refused(tmp_path, base(skills_dir="skills", skills_dirs=["other"]))
    assert error.key == "skills_dirs"
    assert "skills_dir" in error.message and "skills_dirs" in error.message


@pytest.mark.parametrize(
    ("value", "key"),
    [
        ([], "skills_dirs"),
        ("skills", "skills_dirs"),
        (123, "skills_dirs"),
        ([""], "skills_dirs[0]"),
        (["skills", 42], "skills_dirs[1]"),
        (["skills", "a\x00b"], "skills_dirs[1]"),
        (["skills", "missing"], "skills_dirs[1]"),
    ],
)
def test_skills_dirs_errors(tmp_path: Path, value: Any, key: str) -> None:
    error = refused(tmp_path, base(skills_dirs=value))
    assert error.key == key
    assert key in error.message


def test_skills_dirs_entry_not_a_directory(tmp_path: Path) -> None:
    (tmp_path / "not-a-dir").write_text("file\n")
    error = refused(tmp_path, base(skills_dirs=["not-a-dir"]))
    assert error.key == "skills_dirs[0]"
    assert "skills_dirs[0]" in error.message


def test_state_dir_created_private(tmp_path: Path) -> None:
    settings, _ = load_config(write(tmp_path, base()))
    assert not settings.state_dir.exists()
    prepare_state_dir(settings)
    assert stat.S_IMODE(settings.state_dir.stat().st_mode) == 0o700


def test_state_dir_under_a_regular_file(tmp_path: Path) -> None:
    (tmp_path / "file.txt").write_text("x")
    settings, _ = load_config(write(tmp_path, base(state_dir="file.txt/state")))
    with pytest.raises(ConfigError) as caught:
        prepare_state_dir(settings)
    assert caught.value.key == "state_dir"


# -- tokens -------------------------------------------------------------------


def with_token_file(tmp_path: Path, content: bytes, **top: Any) -> dict[str, Any]:
    (tmp_path / "d.token").write_bytes(content)
    data = base(**top)
    data["server"] = {"token_file": "d.token", **data.get("server", {})}
    return data


def test_token_file_with_and_without_a_line_feed(tmp_path: Path) -> None:
    token = make_token()
    for content in (token.encode(), (token + "\n").encode()):
        _, secrets = load_config(write(tmp_path, with_token_file(tmp_path, content)))
        assert secrets.dispatcher_token == token


@pytest.mark.parametrize(
    "content",
    [b"kaban_secret-typo\n", b"", b"x\n\n", ("kaban_" + "A" * 64).encode()],
)
def test_token_file_that_is_not_a_token(tmp_path: Path, content: bytes) -> None:
    error = refused(tmp_path, with_token_file(tmp_path, content))
    assert error.key == "server.token_file"
    assert str(tmp_path / "d.token") in error.message
    assert "secret-typo" not in error.message


def test_token_file_with_two_line_feeds(tmp_path: Path) -> None:
    content = (make_token() + "\n\n").encode()
    assert refused(tmp_path, with_token_file(tmp_path, content)).key == (
        "server.token_file"
    )


def test_reporter_token_file_missing(tmp_path: Path) -> None:
    error = refused(tmp_path, profile_with(reporter_token_file="none.token"))
    assert error.key == "profiles.stand-in.reporter_token_file"
    assert str(tmp_path / "none.token") in error.message


def test_token_pasted_into_env(tmp_path: Path) -> None:
    pasted = "kaban_" + "0123456789abcdef" * 4
    error = refused(tmp_path, profile_with(env={"HARNESS_KEY": pasted}))
    assert error.key == "profiles.stand-in.env.HARNESS_KEY"
    assert "0123456789abcdef0123456789abcdef" not in error.message


def test_token_anywhere_in_the_file(tmp_path: Path) -> None:
    pasted = "kaban_" + "ABCDEF0123456789" * 4
    error = refused(tmp_path, profile_with(command=[sys.executable, f"--t={pasted}"]))
    assert error.key == "profiles.stand-in.command[1]"
    assert pasted not in error.message


@pytest.mark.parametrize(
    "url", ["http://kaban.example:4100", "http://[::1]:4100", "http://10.0.0.1:4100"]
)
def test_plain_http_to_another_host_with_a_token(tmp_path: Path, url: str) -> None:
    data = with_token_file(tmp_path, make_token().encode(), server={"url": url})
    assert refused(tmp_path, data).key == "server.url"


@pytest.mark.parametrize(
    "url",
    [
        "http://localhost:4100",
        "http://LOCALHOST:4100/",
        "http://127.0.0.1:4100",
        "https://kaban.example",
        "https://[::1]:4100",
    ],
)
def test_safe_addresses_with_a_token(tmp_path: Path, url: str) -> None:
    data = with_token_file(tmp_path, make_token().encode(), server={"url": url})
    settings, _ = load_config(write(tmp_path, data))
    assert settings.server.url == url


def test_reporter_token_must_differ(tmp_path: Path) -> None:
    token = make_token()
    (tmp_path / "r.token").write_text(token)
    data = with_token_file(tmp_path, token.encode())
    data["profiles"]["stand-in"]["reporter_token_file"] = "r.token"
    error = refused(tmp_path, data)
    assert error.key == "profiles.stand-in.reporter_token_file"
    assert token not in error.message


# -- settings in effect -------------------------------------------------------


def test_settings_json_for_c(tmp_path: Path) -> None:
    folder = tmp_path / "F"
    folder.mkdir()
    program = str(Path(sys.executable))
    token = make_token()
    (folder / "d.token").write_text(token)
    data = {
        "actor": "dispatcher",
        "server": {"url": "http://127.0.0.1:4555", "token_file": "d.token"},
        "timing": {
            "sweep_interval": 2,
            "request_timeout": 2,
            "retry_initial": 0.2,
            "retry_max": 1,
            "start_timeout": 5,
            "kill_grace": 1,
            "exit_grace": 1,
            "stop_timeout": 10,
        },
        "profiles": {
            "stand-in": {
                "command": [program, "{card}", "{run}"],
                "reporter": "agent:stand-in",
                "timeout": 20,
            }
        },
    }
    settings, _ = load_config(write(folder, data))
    expected: dict[str, Any] = {
        "actor": "dispatcher",
        "boards": None,
        "state_dir": str(folder / "state"),
        "skills_dir": str(folder / "skills"),
        "skills_dirs": [str(folder / "skills")],
        "max_runs": 4,
        "log_file": None,
        "server": {
            "url": "http://127.0.0.1:4555",
            "token_file": str(folder / "d.token"),
        },
        "timing": {
            "sweep_interval": 2,
            "stream_silence": 15,
            "request_timeout": 2,
            "retry_initial": 0.2,
            "retry_max": 1,
            "start_timeout": 5,
            "kill_grace": 1,
            "exit_grace": 1,
            "stop_timeout": 10,
            "monitor_interval": 30.0,
            "stall_threshold": 300.0,
        },
        "profiles": {
            "stand-in": {
                "command": [program, "{card}", "{run}"],
                "reporter": "agent:stand-in",
                "reporter_token_file": None,
                "workdir": None,
                "timeout": 20,
                "max_parallel": 1,
                "output_limit": 1_048_576,
                "default_eta_seconds": None,
                "env": {},
                "inherit_env": [],
            }
        },
    }
    found = settings_json(settings)
    assert found == expected
    assert token not in repr(found)


def test_reporter_relaxed_without_tokens_and_strict_with_tokens(
    tmp_path: Path,
) -> None:
    # Without tokens: reporter may equal actor, or be omitted (defaults to actor).
    same_cfg = write(tmp_path, profile_with(reporter="dispatcher"), name="same.toml")
    same_settings, _ = load_config(same_cfg)
    assert same_settings.profiles["stand-in"].reporter == "dispatcher"

    omitted_data = profile_with()
    del omitted_data["profiles"]["stand-in"]["reporter"]
    omitted_settings, _ = load_config(write(tmp_path, omitted_data, name="omit.toml"))
    assert omitted_settings.profiles["stand-in"].reporter == "dispatcher"

    # With any token configured: reporter != actor and required reporter remain strict.
    tok = make_token()
    (tmp_path / "d.token").write_text(tok)
    same_with_tok = profile_with(reporter="dispatcher")
    same_with_tok["server"] = {"token_file": "d.token"}
    assert refused(tmp_path, same_with_tok).key == "profiles.stand-in.reporter"

    omit_with_tok = profile_with()
    del omit_with_tok["profiles"]["stand-in"]["reporter"]
    omit_with_tok["server"] = {"token_ref": "env:D_TOK"}
    assert refused(tmp_path, omit_with_tok).key == "profiles.stand-in.reporter"

    same_with_rep_tok = profile_with(
        reporter="dispatcher", reporter_token_ref="env:R_TOK"
    )
    assert refused(tmp_path, same_with_rep_tok).key == "profiles.stand-in.reporter"


def test_shared_configuration_file_mode_relaxed_without_tokens_and_enforced_with_tokens(
    tmp_path: Path,
) -> None:
    # Without tokens: non-0600 permissions are accepted.
    no_tok_path = write(tmp_path, base(), name="notok.toml")
    for mode in (0o644, 0o620, 0o604):
        no_tok_path.chmod(mode)
        load_config(no_tok_path)

    # With server token_file, server token_ref, or reporter token_ref: 0600 is enforced.
    (tmp_path / "d.token").write_text(make_token())
    variants = [
        with_token_file(tmp_path, make_token().encode()),
        base(server={"token_ref": "env:D_TOK"}),
        profile_with(reporter_token_ref="env:R_TOK"),
    ]
    for idx, data in enumerate(variants):
        path = write(tmp_path, data, name=f"tok-{idx}.toml")
        for mode in (0o644, 0o620, 0o604):
            path.chmod(mode)
            with pytest.raises(ConfigError) as caught:
                load_config(path, env={"D_TOK": make_token(), "R_TOK": make_token()})
            assert str(path) in caught.value.message
        path.chmod(0o600)
        load_config(path, env={"D_TOK": make_token(), "R_TOK": make_token()})


@pytest.mark.parametrize("which", ["server", "reporter"])
def test_shared_token_files_are_refused(tmp_path: Path, which: str) -> None:
    data = with_token_file(tmp_path, make_token().encode())
    (tmp_path / "r.token").write_text(make_token())
    data["profiles"]["stand-in"]["reporter_token_file"] = "r.token"
    name, key = (
        ("d.token", "server.token_file")
        if which == "server"
        else ("r.token", "profiles.stand-in.reporter_token_file")
    )
    (tmp_path / name).chmod(0o640)
    error = refused(tmp_path, data)
    assert error.key == key and str(tmp_path / name) in error.message


def test_settings_hide_env_values(tmp_path: Path) -> None:
    data = profile_with(env={"HARNESS_MODE": "plan", "API_HINT": "visible?"})
    data["profiles"]["stand-in"]["inherit_env"] = ["SSH_AUTH_SOCK"]
    settings, _ = load_config(write(tmp_path, data))
    found = settings_json(settings)["profiles"]["stand-in"]
    assert found["env"] == {"HARNESS_MODE": "***", "API_HINT": "***"}
    assert found["inherit_env"] == ["SSH_AUTH_SOCK"]
    assert "visible?" not in repr(settings_json(settings))


@pytest.mark.parametrize(
    ("value", "key"),
    [
        (["KABAN_TOKEN"], "profiles.stand-in.inherit_env[0]"),
        (["KABAN_NO_CONFIG"], "profiles.stand-in.inherit_env[0]"),
        (["OK", "1BAD"], "profiles.stand-in.inherit_env[1]"),
        ("SSH_AUTH_SOCK", "profiles.stand-in.inherit_env"),
    ],
)
def test_inherit_env_errors(tmp_path: Path, value: Any, key: str) -> None:
    assert refused(tmp_path, profile_with(inherit_env=value)).key == key


# -- the program lookup -------------------------------------------------------


def lookup_errors(folder: Path, data: dict[str, Any]) -> list[ConfigError]:
    from kaban_dispatcher.adapters.command import CommandAdapter
    from kaban_dispatcher.log import Log

    settings, _ = load_config(write(folder, data))
    adapter = CommandAdapter(Log(), settings.config_dir, {"PATH": str(folder / "bin")})
    return adapter.check(settings.profiles["stand-in"])


def test_program_not_found(tmp_path: Path) -> None:
    errors = lookup_errors(tmp_path, profile_with(command=["no-such-program-here"]))
    assert [error.key for error in errors] == ["profiles.stand-in.command[0]"]


def test_program_found_on_the_commands_path(tmp_path: Path) -> None:
    (tmp_path / "bin").mkdir()
    program = tmp_path / "bin" / "harness"
    program.write_text("#!/bin/sh\n")
    program.chmod(0o755)
    assert lookup_errors(tmp_path, profile_with(command=["harness"])) == []
    elsewhere = tmp_path / "other"
    elsewhere.mkdir()
    (elsewhere / "harness").write_text("#!/bin/sh\n")
    (elsewhere / "harness").chmod(0o755)
    data = profile_with(command=["harness"], env={"PATH": str(elsewhere)})
    assert lookup_errors(tmp_path, data) == []


def test_program_path_from_the_configuration_folder(tmp_path: Path) -> None:
    (tmp_path / "tools").mkdir()
    program = tmp_path / "tools" / "harness"
    program.write_text("#!/bin/sh\n")
    assert len(lookup_errors(tmp_path, profile_with(command=["tools/harness"]))) == 1
    program.chmod(0o755)
    assert lookup_errors(tmp_path, profile_with(command=["tools/harness"])) == []


def test_opencode_profile_keys_and_cross_adapter_guard(tmp_path: Path) -> None:
    data = {
        "actor": "dispatcher",
        "profiles": {
            "oc": {
                "adapter": "opencode",
                "reporter": "agent:oc",
                "agent": "build",
                "skip_permissions": True,
                "server_url": "http://127.0.0.1:4096",
            }
        },
    }
    settings, _ = load_config(write(tmp_path, data))
    p = settings.profiles["oc"]
    assert p.command == ("opencode",)
    assert p.agent == "build"
    assert p.skip_permissions is True
    assert p.server_url == "http://127.0.0.1:4096"

    assert refused(tmp_path, profile_with(agent="build")).key == (
        "profiles.stand-in.agent"
    )
    assert (
        refused(tmp_path, profile_with(server_url="http://127.0.0.1:4096")).key
        == "profiles.stand-in.server_url"
    )


def test_pi_profile_keys_and_cross_adapter_guard(tmp_path: Path) -> None:
    data = {
        "actor": "dispatcher",
        "profiles": {
            "pi-dev": {
                "adapter": "pi",
                "reporter": "agent:pi-dev",
                "provider": "anthropic",
                "model": "claude-sonnet-4-6",
                "effort": "minimal",
                "allowed_tools": ["read", "grep", "find", "ls"],
                "offline": True,
                "approve": True,
            }
        },
    }
    settings, _ = load_config(write(tmp_path, data))
    p = settings.profiles["pi-dev"]
    assert p.command == ("pi",)
    assert p.provider == "anthropic"
    assert p.model == "claude-sonnet-4-6"
    assert p.effort == "minimal"
    assert p.allowed_tools == ("read", "grep", "find", "ls")
    assert p.offline is True
    assert p.approve is True

    # Pi-only keys rejected on command profiles.
    assert refused(tmp_path, profile_with(provider="anthropic")).key == (
        "profiles.stand-in.provider"
    )
    assert refused(tmp_path, profile_with(offline=True)).key == (
        "profiles.stand-in.offline"
    )
    assert refused(tmp_path, profile_with(approve=True)).key == (
        "profiles.stand-in.approve"
    )

    # provider without model rejected on pi profiles.
    no_model = {
        "actor": "dispatcher",
        "profiles": {
            "pi-dev": {
                "adapter": "pi",
                "reporter": "agent:pi-dev",
                "provider": "anthropic",
            }
        },
    }
    assert refused(tmp_path, no_model).key == "profiles.pi-dev.provider"


# -- secret_ref (token_ref / reporter_token_ref) ------------------------------


def test_token_ref_env_file_and_keychain(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    d_tok = make_token()
    r_tok = make_token()
    fake_home = tmp_path / "home"
    (fake_home / "sec").mkdir(parents=True)
    (fake_home / "sec" / "r.token").write_text(r_tok + "\n")

    cfg = write(
        tmp_path,
        {
            **base(server={"token_ref": "env:DISPATCHER_TOK"}),
            "profiles": {
                "stand-in": {
                    "command": [sys.executable, "{card}", "{run}"],
                    "reporter": "agent:stand-in",
                    "reporter_token_ref": "file:~/sec/r.token",
                }
            },
        },
    )
    settings, secrets = load_config(
        cfg, env={"HOME": str(fake_home), "DISPATCHER_TOK": d_tok}
    )
    assert settings.server.token_file is None
    assert settings.server.token_ref == "env:DISPATCHER_TOK"
    assert settings.profiles["stand-in"].reporter_token_file is None
    assert settings.profiles["stand-in"].reporter_token_ref == "file:~/sec/r.token"
    assert secrets.dispatcher_token == d_tok
    assert secrets.reporter_tokens["stand-in"] == r_tok
    serialized = settings_json(settings)
    assert serialized["server"]["token_ref"] == "env:DISPATCHER_TOK"
    assert (
        serialized["profiles"]["stand-in"]["reporter_token_ref"] == "file:~/sec/r.token"
    )
    assert d_tok not in repr(serialized)
    assert r_tok not in repr(serialized)

    # Keychain ref (mocked subprocess.run, never touches real Keychain).
    monkeypatch.setattr(sys, "platform", "darwin")
    kc_d = make_token()
    kc_r = make_token()

    def fake_run(
        cmd: list[str], **_kwargs: object
    ) -> subprocess.CompletedProcess[bytes]:
        acct = cmd[cmd.index("-a") + 1]
        val = kc_d if acct == "dispatcher" else kc_r
        return subprocess.CompletedProcess(
            cmd, 0, stdout=(val + "\n").encode(), stderr=b""
        )

    monkeypatch.setattr(subprocess, "run", fake_run)
    kc_cfg = write(
        tmp_path,
        {
            **base(server={"token_ref": "keychain:databeets.kaban/dispatcher"}),
            "profiles": {
                "stand-in": {
                    "command": [sys.executable, "{card}", "{run}"],
                    "reporter": "agent:stand-in",
                    "reporter_token_ref": "keychain:databeets.kaban/agent:stand-in",
                }
            },
        },
        name="kc.toml",
    )
    _, kc_secrets = load_config(kc_cfg)
    assert kc_secrets.dispatcher_token == kc_d
    assert kc_secrets.reporter_tokens["stand-in"] == kc_r


def test_token_ref_non_macos_and_keychain_missing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cfg = write(tmp_path, base(server={"token_ref": "keychain:databeets.kaban/disp"}))
    monkeypatch.setattr(sys, "platform", "linux")
    with pytest.raises(ConfigError) as non_mac:
        load_config(cfg)
    assert non_mac.value.key == "server.token_ref"
    assert (
        "keychain: token_ref is only supported on macOS; use file: or env: instead"
        in non_mac.value.message
    )

    monkeypatch.setattr(sys, "platform", "darwin")

    def missing_run(
        cmd: list[str], **_kwargs: object
    ) -> subprocess.CompletedProcess[bytes]:
        return subprocess.CompletedProcess(cmd, 44, stdout=b"", stderr=b"not found")

    monkeypatch.setattr(subprocess, "run", missing_run)
    with pytest.raises(ConfigError) as not_found:
        load_config(cfg)
    assert not_found.value.key == "server.token_ref"
    assert "not found" in not_found.value.message


def test_token_ref_mutual_exclusivity_permissions_http_and_equality(
    tmp_path: Path,
) -> None:
    tok = make_token()
    (tmp_path / "d.token").write_text(tok)
    (tmp_path / "r.token").write_text(tok)

    # Mutual exclusivity on server and profile.
    err_srv = refused(
        tmp_path, base(server={"token_file": "d.token", "token_ref": "env:D_TOK"})
    )
    assert err_srv.key == "server.token_ref"

    err_prof = refused(
        tmp_path,
        profile_with(reporter_token_file="r.token", reporter_token_ref="env:R_TOK"),
    )
    assert err_prof.key == "profiles.stand-in.reporter_token_ref"

    # file: ref still enforces 0600 permissions.
    (tmp_path / "d.token").chmod(0o644)
    err_perm = refused(tmp_path, base(server={"token_ref": "file:d.token"}))
    assert err_perm.key == "server.token_ref"
    assert "group or others" in err_perm.message
    (tmp_path / "d.token").chmod(0o600)

    # Plain HTTP to non-loopback rejected for server.token_ref and reporter_token_ref.
    err_http_srv = refused(
        tmp_path,
        base(server={"url": "http://kaban.example:4180", "token_ref": "env:D_TOK"}),
    )
    assert err_http_srv.key == "server.url"

    err_http_prof = refused(
        tmp_path,
        {
            **base(server={"url": "http://[::1]:4180"}),
            "profiles": {
                "stand-in": {
                    "command": [sys.executable, "{card}", "{run}"],
                    "reporter": "agent:stand-in",
                    "reporter_token_ref": "env:R_TOK",
                }
            },
        },
    )
    assert err_http_prof.key == "server.url"

    # reporter_token != dispatcher_token enforced across *_file and *_ref.
    cfg_same = write(
        tmp_path,
        {
            **base(server={"token_ref": "env:D_TOK"}),
            "profiles": {
                "stand-in": {
                    "command": [sys.executable, "{card}", "{run}"],
                    "reporter": "agent:stand-in",
                    "reporter_token_file": "r.token",
                }
            },
        },
    )
    with pytest.raises(ConfigError) as same_err:
        load_config(cfg_same, env={"D_TOK": tok})
    assert same_err.value.key == "profiles.stand-in.reporter_token_file"
    assert "server.token_ref" in same_err.value.message
    assert tok not in same_err.value.message

    cfg_same2 = write(
        tmp_path,
        {
            **base(server={"token_file": "d.token"}),
            "profiles": {
                "stand-in": {
                    "command": [sys.executable, "{card}", "{run}"],
                    "reporter": "agent:stand-in",
                    "reporter_token_ref": "env:R_TOK",
                }
            },
        },
    )
    with pytest.raises(ConfigError) as same_err2:
        load_config(cfg_same2, env={"R_TOK": tok})
    assert same_err2.value.key == "profiles.stand-in.reporter_token_ref"
    assert "server.token_file" in same_err2.value.message


# -- shared config.toml inheritance -------------------------------------------


def test_dedicated_config_inherits_url_from_shared_config_toml(tmp_path: Path) -> None:
    (tmp_path / "skills").mkdir()
    disp = write(tmp_path, base(), name="dispatcher.toml")

    # 1. Explicit env={} with no sibling/DATABEETS_CONFIG keeps default 4180.
    settings, _ = load_config(disp, env={})
    assert settings.server.url == "http://127.0.0.1:4180"

    # 2. XDG $XDG_CONFIG_HOME/databeets/config.toml ([client].url) is inherited.
    xdg = tmp_path / "xdg"
    (xdg / "databeets").mkdir(parents=True)
    (xdg / "databeets" / "config.toml").write_text(
        '[client]\nurl = "http://127.0.0.1:4191"\n'
    )
    s_xdg, _ = load_config(disp, env={"XDG_CONFIG_HOME": str(xdg)})
    assert s_xdg.server.url == "http://127.0.0.1:4191"

    # 3. Sibling config.toml (top-level url) overrides XDG.
    (tmp_path / "config.toml").write_text('url = "http://127.0.0.1:4192"\n')
    s_sib, _ = load_config(disp, env={"XDG_CONFIG_HOME": str(xdg)})
    assert s_sib.server.url == "http://127.0.0.1:4192"

    # 4. DATABEETS_CONFIG overrides sibling.
    override_cfg = tmp_path / "override.toml"
    override_cfg.write_text('url = "http://127.0.0.1:4193"\n')
    s_env, _ = load_config(
        disp, env={"XDG_CONFIG_HOME": str(xdg), "DATABEETS_CONFIG": str(override_cfg)}
    )
    assert s_env.server.url == "http://127.0.0.1:4193"

    # 5. Explicit server.url in dispatcher.toml overrides everything.
    explicit = write(
        tmp_path, base(server={"url": "http://127.0.0.1:4555"}), name="explicit.toml"
    )
    s_exp, _ = load_config(
        explicit,
        env={"XDG_CONFIG_HOME": str(xdg), "DATABEETS_CONFIG": str(override_cfg)},
    )
    assert s_exp.server.url == "http://127.0.0.1:4555"


def test_shared_config_toml_with_dispatcher_table(tmp_path: Path) -> None:
    (tmp_path / "s1").mkdir()
    (tmp_path / "s2").mkdir()
    (tmp_path / "override-skills").mkdir()
    shared = tmp_path / "config.toml"
    shared.write_text(
        'url = "http://127.0.0.1:4195"\n'
        'skills = ["s1", "s2"]\n'
        'org_brain = "brain"\n'
        'repos_dir = "repos"\n'
        "[server]\n"
        "port = 4195\n"
        "[client]\n"
        'url = "http://127.0.0.1:4999"\n'
        "[agents]\n"
        'harness = "claude"\n'
        "[inlets]\n"
        'channel = "general"\n'
        "[dispatcher]\n"
        'actor = "dispatcher"\n'
        'state_dir = "disp-state"\n'
        "[dispatcher.server]\n"
        'token_ref = "env:SHARED_D_TOK"\n'
        "[dispatcher.profiles.stand-in]\n"
        f'command = ["{sys.executable}", "{{card}}"]\n'
        'reporter = "agent:stand-in"\n'
    )
    tok = make_token()
    settings, secrets = load_config(shared, env={"SHARED_D_TOK": tok})
    assert settings.actor == "dispatcher"
    assert settings.state_dir == tmp_path / "disp-state"
    assert settings.skills_dirs == (tmp_path / "s1", tmp_path / "s2")
    assert settings.server.url == "http://127.0.0.1:4195"
    assert settings.server.token_ref == "env:SHARED_D_TOK"
    assert secrets.dispatcher_token == tok

    # Explicit [dispatcher.server].url and [dispatcher].skills_dir win over top-level.
    shared_override = tmp_path / "override-config.toml"
    shared_override.write_text(
        'url = "http://127.0.0.1:4195"\n'
        'skills = ["s1"]\n'
        "[dispatcher]\n"
        'actor = "dispatcher"\n'
        'skills_dir = "override-skills"\n'
        "[dispatcher.server]\n"
        'url = "http://127.0.0.1:4333"\n'
        "[dispatcher.profiles.stand-in]\n"
        f'command = ["{sys.executable}"]\n'
        'reporter = "agent:stand-in"\n'
    )
    s2, _ = load_config(shared_override, env={})
    assert s2.server.url == "http://127.0.0.1:4333"
    assert s2.skills_dirs == (tmp_path / "override-skills",)


# -- step 2: shared config, [agents], [runners], yolo, outside-text -----------


def test_minimal_shared_config_toml_defaults(tmp_path: Path) -> None:
    fake_home = tmp_path / "home"
    skills_dir = fake_home / ".config" / "databeets" / "skills"
    skills_dir.mkdir(parents=True)
    cfg = fake_home / ".config" / "databeets" / "config.toml"
    cfg.write_text(
        'url       = "http://127.0.0.1:4180"\n'
        'org_brain = "~/org-brain"\n'
        'repos_dir = "~/repos/databeets"\n'
        'skills    = ["~/.config/databeets/skills"]\n'
        "\n"
        "[agents]\n"
        'harness = "claude"\n'
        'model   = "claude-sonnet-4-6"\n'
        "yolo    = true\n"
        "\n"
        "[runners.context-analyst]\n"
        'model  = "claude-opus-4-6"\n'
        'effort = "high"\n'
    )
    cfg.chmod(0o644)
    settings, secrets = load_config(cfg, env={"HOME": str(fake_home)})
    assert secrets.dispatcher_token is None
    assert settings.warnings == ()
    assert settings.actor == "dispatcher"
    assert settings.state_dir == (
        fake_home / ".local" / "share" / "databeets" / "dispatcher"
    )
    assert settings.skills_dirs == (skills_dir,)
    assert settings.server.url == "http://127.0.0.1:4180"
    assert settings.org_brain == fake_home / "org-brain"
    assert settings.default_runner == "default"

    default_p = settings.profiles["default"]
    assert default_p.adapter == "claude"
    assert default_p.command == ("claude",)
    assert default_p.model == "claude-sonnet-4-6"
    assert default_p.yolo is True
    assert default_p.reporter == "dispatcher"
    assert default_p.workdir == fake_home / "org-brain"
    assert default_p.repos_dir == fake_home / "repos" / "databeets"

    ca = settings.profiles["context-analyst"]
    assert ca.adapter == "claude"
    assert ca.command == ("claude",)
    assert ca.model == "claude-opus-4-6"
    assert ca.effort == "high"
    assert ca.yolo is True
    assert ca.reporter == "dispatcher"
    assert ca.workdir == fake_home / "org-brain"
    assert ca.repos_dir == fake_home / "repos" / "databeets"

    ot = settings.profiles["outside-text"]
    assert ot.adapter == "claude"
    assert ot.model == "claude-sonnet-4-6"
    assert ot.yolo is False
    assert ot.skip_permissions is False
    assert ot.worktree is False
    assert ot.workdir == fake_home / "org-brain"
    assert ot.repos_dir is None
    assert ot.permission_mode == "dontAsk"
    assert ot.allowed_tools == (
        "Read",
        "Write",
        "Edit",
        "Glob",
        "Grep",
        "Bash(kaban *)",
        "mcp__slack__*",
    )
    assert ot.enforces_outside_text is True

    serialized = settings_json(settings)
    assert serialized["default_runner"] == "default"
    assert serialized["org_brain"] == str(fake_home / "org-brain")
    assert serialized["profiles"]["default"]["yolo"] is True
    assert serialized["profiles"]["context-analyst"]["yolo"] is True
    assert "yolo" not in serialized["profiles"]["outside-text"]


def test_defaults_alias_and_agy_harness_alias(tmp_path: Path) -> None:
    (tmp_path / "skills").mkdir()
    cfg = tmp_path / "config.toml"
    cfg.write_text('[defaults]\nharness = "agy"\nmodel = "gemini-3-pro"\nyolo = true\n')
    settings, _ = load_config(cfg, env={"HOME": str(tmp_path)})
    assert settings.default_runner == "default"
    default_p = settings.profiles["default"]
    assert default_p.adapter == "antigravity"
    assert default_p.command == ("agy",)
    assert default_p.model == "gemini-3-pro"
    assert default_p.yolo is True
    ot = settings.profiles["outside-text"]
    assert ot.adapter == "antigravity"
    assert ot.yolo is False
    assert ot.worktree is False
    assert ot.enforces_outside_text is False


def test_runners_inheritance_adapter_switch_and_env_merge(tmp_path: Path) -> None:
    (tmp_path / "skills").mkdir()
    (tmp_path / "repos" / "a").mkdir(parents=True)
    cfg = tmp_path / "config.toml"
    cfg.write_text(
        "[agents]\n"
        'harness = "claude"\n'
        'model = "claude-sonnet-4-6"\n'
        'permission_mode = "dontAsk"\n'
        "yolo = true\n"
        "timeout = 1800\n"
        'env = { A = "1", B = "2" }\n'
        'repos = { "org/a" = "repos/a" }\n'
        "\n"
        "[runners.pi-worker]\n"
        'harness = "pi"\n'
        'model = "qwen3-coder:32b"\n'
        'effort = "off"\n'
        'env = { B = "3", C = "4" }\n'
    )
    settings, _ = load_config(cfg, env={"HOME": str(tmp_path)})
    pi_p = settings.profiles["pi-worker"]
    assert pi_p.adapter == "pi"
    assert pi_p.command == ("pi",)
    assert pi_p.model == "qwen3-coder:32b"
    assert pi_p.effort == "off"
    assert pi_p.permission_mode is None
    assert pi_p.yolo is True
    assert pi_p.timeout == 1800
    assert dict(pi_p.env) == {"A": "1", "B": "3", "C": "4"}
    assert dict(pi_p.repos) == {"org/a": tmp_path / "repos" / "a"}


def test_partial_agents_with_explicit_default_runner(tmp_path: Path) -> None:
    (tmp_path / "skills").mkdir()
    cfg = tmp_path / "dispatcher.toml"
    cfg.write_text(
        'default_runner = "coder"\n'
        "[agents]\n"
        "yolo = true\n"
        "timeout = 900\n"
        "[runners.coder]\n"
        'harness = "pi"\n'
        'model = "local-model"\n'
    )
    settings, _ = load_config(cfg)
    assert settings.default_runner == "coder"
    assert "default" not in settings.profiles
    assert settings.profiles["coder"].yolo is True
    assert settings.profiles["coder"].timeout == 900
    ot = settings.profiles["outside-text"]
    assert ot.adapter == "pi"
    assert ot.yolo is False
    assert ot.worktree is False
    assert ot.allowed_tools == ("read", "write", "edit", "grep", "find", "ls")
    assert ot.enforces_outside_text is True

    bad = tmp_path / "bad.toml"
    bad.write_text(
        cfg.read_text().replace('default_runner = "coder"', 'default_runner = "nope"')
    )
    with pytest.raises(ConfigError) as caught:
        load_config(bad)
    assert caught.value.key == "default_runner"


def test_outside_text_user_overrides_via_runners_and_profiles(tmp_path: Path) -> None:
    (tmp_path / "skills").mkdir()
    brain = tmp_path / "brain"
    brain.mkdir()
    cfg = tmp_path / "config.toml"
    cfg.write_text(
        'org_brain = "brain"\n'
        "[agents]\n"
        'harness = "claude"\n'
        'model = "claude-sonnet-4-6"\n'
        "yolo = true\n"
        "[runners.outside-text]\n"
        'model = "claude-haiku-4-5"\n'
    )
    settings, _ = load_config(cfg, env={"HOME": str(tmp_path)})
    ot = settings.profiles["outside-text"]
    assert ot.model == "claude-haiku-4-5"
    assert ot.yolo is False
    assert ot.worktree is False
    assert ot.workdir == brain
    assert ot.permission_mode == "dontAsk"
    assert ot.enforces_outside_text is True


def test_yolo_accepted_on_all_adapters_and_plaintext_token_still_fatal(
    tmp_path: Path,
) -> None:
    (tmp_path / "skills").mkdir()
    for adapter in ("command", "claude", "antigravity", "opencode", "pi"):
        prof: dict[str, Any] = {"adapter": adapter, "yolo": True}
        if adapter == "command":
            prof["command"] = [sys.executable]
        p_cfg = write(
            tmp_path,
            {"actor": "dispatcher", "profiles": {"p": prof}},
            name=f"{adapter}.toml",
        )
        p_cfg.chmod(0o644)
        s, _ = load_config(p_cfg)
        assert s.profiles["p"].yolo is True
        assert settings_json(s)["profiles"]["p"]["yolo"] is True

    # Even without token files and with 0644 config, plaintext token stays fatal.
    leaked = write(
        tmp_path,
        profile_with(env={"KEY": make_token()}),
        name="leaked.toml",
    )
    leaked.chmod(0o644)
    with pytest.raises(ConfigError) as caught:
        load_config(leaked)
    assert caught.value.key == "profiles.stand-in.env.KEY"
