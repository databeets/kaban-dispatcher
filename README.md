# Kaban dispatcher

`kaban-dispatcher` is an optional program that runs beside a Kaban server, the kanban board that is the system of record for a personal "AI factory". Each Kaban board has a workflow, and some of its lanes are of kind `agent`: entering one means an agent should work the card. Kaban itself stays passive. It owns the state and the rules, emits events, never starts an agent and holds no agent credentials. The dispatcher is the part that acts:

- it listens to the server's event stream, with a periodic sweep as a backup;
- when a card enters an `agent` lane whose runner profile it serves, it claims a run for the card;
- it finds the lane's skill (prose instructions) and the runner profile (what to start, where, for how long, with which credentials) in its own configuration, and starts the harness command for it;
- the agent writes its results onto the card and reports an outcome (`done`, `needs-input` or `failed`) through Kaban;
- the dispatcher then makes the move the board's workflow names for that outcome.

It has no model inside. Any AI orchestration happens inside one lane, within the harness the dispatcher starts. Several dispatchers can run side by side, each serving its own runner profiles, on one machine or several; the server's claim rule makes sure a card is taken once.

Status: built and tested against real SQLite Kaban servers (originating from `openspec/changes/archive/2026-11-28-add-dispatcher/`), supporting 5 adapters (`command`, `claude`, `antigravity`, `opencode`, `pi`), per-card git worktrees, periodic 30s ETA/stuck monitoring (`PUT .../eta`), and configurable concurrency.

## The same-user limit: read this first

**The command runs as you, the user who runs the dispatcher, and can read anything you can**: the configuration, the dispatcher's own token file and every other profile's reporter token file included. The reporter token keeps a well-behaved agent's reports apart from the dispatcher's; it is **not a security boundary**. An agent you do not trust must run in a sandbox or as another user, which this version does not do.

What this version does to narrow accidental leaks: it refuses a configuration or token file that the group or others may read or write; it gives the command a minimal environment (secrets in your own environment do not reach it unless a profile names them in `inherit_env`); and it shows no token and no `env` value in its log.

## What it needs from the Kaban server

The Kaban server is a separate project. This program is only a client of its HTTP API and event stream, as defined by Kaban's live OpenAPI contract (`cli/tests/openapi*.snapshot.json`) and test suites (`server/`, `cli/`, `web/`, and `e2e/`): board workflows (lane kinds, `skill`, `runner`, actor kinds, `outcomes`), runs (claim, report, the card's run of its current visit, `run.changed` events), actor identity (tokens and `whoami`), comments and the stream ping. It never reads or writes the server's data files.

## Building

Python 3.14 managed with `uv`, standard library only at run time.

```
uv sync
uv run kaban-dispatcher --version
```

The quality gate, from the repository root, all exiting 0:

```
uv run ruff format --check .
uv run ruff check .
uv run mypy
uv run pytest
```

The tests use a stand-in Kaban server of their own (`tests/fake_kaban.py`) and stand-in commands (`tests/standins/`); nothing in them starts a real agent. `tests/test_end_to_end.py` runs against a real Kaban server only when `KABAN_SERVER_CMD` names its start command, and is skipped otherwise.

## Running

```
kaban-dispatcher [--config <file>] [--check]
kaban-dispatcher --help
kaban-dispatcher --version
```

It runs in the foreground with one configuration file, resolved in order: `--config <file>` (or `--config=<file>`), `KABAN_DISPATCHER_CONFIG` (if set and non-empty), `$XDG_CONFIG_HOME/databeets/dispatcher.toml` or `~/.config/databeets/dispatcher.toml` (if it exists), `$XDG_CONFIG_HOME/databeets/config.toml` or `~/.config/databeets/config.toml` (if it exists and contains `[dispatcher]`, `[agents]`, `[runners]`, or `[profiles]`), or `kaban-dispatcher.toml` in the working directory. A start goes: the configuration (any error stops the start before anything is sent, while unknown keys log `config.unknown_key` warnings), one `dispatcher.started` log line, reaching the server (`GET /api/v1/boards`, retried for up to `timing.start_timeout` seconds), the identity check (`GET /api/v1/whoami`), the event stream, and then the start-up sweep.

`--check` validates the configuration, reaches the server once, makes the identity check, reads each served board's workflow and logs one `check.ok`, `check.problem` or `check.note` line per finding. It sends no `POST`, starts no command and creates no folder.

`SIGTERM` or `SIGINT` (Ctrl-C) stops it: it claims nothing more, ends each command it runs, reports each run it holds that is still open `failed` (note: the dispatcher stopped), makes the `failed` moves the workflows name and exits within `timing.stop_timeout` seconds. A second signal kills every command's process group at once. Runs it could not report by the deadline get a `run.unreported` line and the exit status 1.

To use it on a board: make the board's `agent` lanes name a `skill` and a `runner`, list the dispatcher's actor under `actors.dispatcher`, and name the lanes for `done`, `needs-input` and `failed` under `outcomes`. With identity on, make a token for the dispatcher's actor and one per reporter actor and save each in a file named in the configuration. Then run `kaban-dispatcher --check`, and then `kaban-dispatcher`.

**Each dispatcher needs its own actor name.** A run records only `claimed_by`; two dispatchers sharing one actor would each report the other's runs `failed` as their own lost runs.

### Exit statuses

| Status | Meaning |
| --- | --- |
| 0 | clean stop (every run held was reported or had ended); clean `--check`; `--help`, `--version` |
| 1 | stopped with at least one run left unreported, or an internal error |
| 2 | usage error |
| 3 | configuration error, including a token whose actor is not `actor`, a configuration or token file the group or others may read or write, and a state directory another dispatcher is using |
| 4 | server not reached at start (or by `--check`) |
| 5 | token refused (401), at start or later; it wins over 1 |
| 6 | `--check` found a problem on the server's side |

## Configuration

One TOML file, read once at start-up: top-level keys and the tables `server`, `timing`, `agents` (or `defaults`), `runners` and `profiles` (1 to 50 user profiles, each a table named after a runner). Shared `~/.config/databeets/config.toml` files with `[dispatcher]`, `[agents]`, `[runners]`, or `[profiles]` are also supported: top-level `url` or `[client].url` defaults `server.url`, top-level `skills` defaults `skills_dirs`, top-level `repos_dir` defaults `repos_dir` on agent profiles, top-level `org_brain` defaults `workdir` when omitted (and is recorded on `org_brain`), `actor` defaults to `"dispatcher"`, and `state_dir` defaults to `"~/.local/share/databeets/dispatcher"` (standalone configs keep `"state"`), while unrelated shared sections are ignored. Dedicated files that omit `server.url` also inherit `url` / `[client].url` from a sibling `config.toml`, `$DATABEETS_CONFIG`, or `$XDG_CONFIG_HOME/databeets/config.toml` (`~/.config/databeets/config.toml`) before falling back to `http://127.0.0.1:4180`. Relative paths are taken from the configuration file's folder, not the working directory, and a leading `~` is expanded. Every key not marked required has the default shown; unknown keys record a `config.unknown_key` warning at startup and during `--check`, while invalid values or plaintext tokens raise configuration errors naming the key path (such as `profiles.planner.command[1]`).

```toml
url = "http://127.0.0.1:4180"   # shared config.toml top-level server URL
org_brain = "~/org-brain"       # shared default workdir when profile workdir is omitted
repos_dir = "~/repos/databeets" # shared default repos_dir for agent profiles
skills = ["~/.config/databeets/skills"]  # shared default skills_dirs

[agents]                        # or [defaults]; synthesizes fallback "default" and "outside-text"
harness = "claude"              # claude, opencode, agy (alias for antigravity), pi, command
model = "claude-sonnet-4-6"
yolo = true                     # one switch for non-interactive permission bypass across adapters

[runners.context-analyst]       # inherits unset keys from [agents]/[defaults]
model = "claude-opus-4-6"
effort = "high"
```

Standalone configuration layout:

```toml
actor = "dispatcher"            # required in standalone [profiles] configs; defaults to "dispatcher" in shared configs
boards = ["factory"]            # optional; left out: every board on the server
default_runner = "default"      # optional fallback runner when a lane's runner is omitted or unknown
state_dir = "state"             # run folders, process records, `lock`; every folder 0700 (supports `~`)
# state_dir = "~/.local/share/databeets/dispatcher"
skills_dir = "skills"           # must exist; skill <name> is <dir>/<name>/SKILL.md or <dir>/<name>.md
# skills_dirs = ["~/.config/databeets/skills", "skills"]  # optional ordered list (first match wins); cannot be set with skills_dir
max_runs = 4                    # 1..64, runs in progress in all
log_file = "dispatcher.log"     # optional; every log line is also appended here (supports `~`)
# log_file = "~/.local/state/databeets/logs/kaban-dispatcher.log"

[server]
url = "http://127.0.0.1:4180"   # http(s)://host[:port][/], no path
token_file = "dispatcher.token" # optional; needed with identity on (or use `token_ref`)
# token_ref = "keychain:databeets.kaban/dispatcher"  # alternative to `token_file` (`keychain:`, `file:`, `env:`)

[timing]                        # seconds, integer or decimal
sweep_interval = 30             # 0.1..86400
stream_silence = 15             # 1..3600; no bytes this long: the stream is dead
request_timeout = 10            # 0.1..300; a whole answer, stream excepted
retry_initial = 1               # 0.05..60; first retry delay, then doubled
retry_max = 30                  # retry_initial..3600; the cap of the delays
start_timeout = 30              # 0..3600; reaching the server at start
kill_grace = 10                 # 0.1..600, below stop_timeout; SIGTERM to SIGKILL
exit_grace = 30                 # 0..3600; time to exit after the run has ended
stop_timeout = 30               # 1..3600; the stop's deadline
monitor_interval = 30           # 1..3600; periodic run monitor and ETA update interval
stall_threshold = 300           # 10..86400; idle seconds before flagging a run stuck

[profiles.planner]              # the name is what a lane's runner names
harness = "command"             # alias for adapter (`agy` -> `antigravity`); adapter defaults to "command"
command = ["harness", "--card", "{card}", "--skill", "{skill_file}"]  # required for command adapter
reporter = "agent:planner"      # defaults to actor when no tokens are configured; must differ from actor when tokens are set
reporter_token_file = "planner.token"  # optional; the reporter's token (or use `reporter_token_ref`)
# reporter_token_ref = "keychain:databeets.kaban/agent:planner"  # alternative to `reporter_token_file`
workdir = "work"                # optional; default: org_brain or the run folder
yolo = false                    # optional; maps to adapter permission-skipping flag on agent adapters
timeout = 3600                  # 0.1..604800; the command's time limit
max_parallel = 1                # 1..64; runs of this profile in progress at once
output_limit = 1048576          # bytes, 1024..1073741824; the output file's cap
default_eta_seconds = 360       # optional; 10..604800; cold-start expected run duration
env = { HARNESS_MODE = "plan" } # optional; names must not start with KABAN_
inherit_env = ["SSH_AUTH_SOCK"] # optional; names passed on from your environment, not KABAN_*
```

Rules worth knowing:

- `actor` and each `reporter`: 1 to 100 characters on one line, no outer whitespace, no control characters; when any token (`token_file`, `token_ref`, `reporter_token_file`, or `reporter_token_ref`) is configured, `reporter` must differ from `actor`. When no tokens are configured, `reporter` defaults to `actor` when omitted and may equal `actor`.
- `[agents]` / `[defaults]` and `[runners.<name>]`: `[agents]` (or its `[defaults]` alias) sets shared runner defaults; when `[agents]` names a `harness` (including `"agy"` for `"antigravity"`), `adapter`, or `command`, a fallback `"default"` profile is synthesized and `default_runner` defaults to `"default"`. Each `[runners.<name>]` inherits all unset keys from `[agents]` / `[defaults]`.
- `yolo`: single boolean accepted on all 5 adapters (`claude`: `--dangerously-skip-permissions` when `permission_mode` is unset; `antigravity`: `--dangerously-skip-permissions`; `opencode`: `--auto`; `pi`: `--approve`; `command`: no-op).
- `outside-text` preset and routing: whenever `[agents]` or `default_runner` is configured, a tight `"outside-text"` profile is synthesized (unless explicitly defined under `[profiles.outside-text]` or `[runners.outside-text]`) with `yolo = false`, `skip_permissions = false`, `worktree = false`, `workdir` set to `org_brain` (or the default `workdir`), `permission_mode = "dontAsk"` and `allowed_tools = ["Read", "Write", "Edit", "Glob", "Grep", "Bash(kaban *)", "mcp__slack__*"]` on `claude`, or `allowed_tools = ["read", "write", "edit", "grep", "find", "ls"]` on `pi`. Cards whose `type` is `"slack-amy"` or starts with `"slack-"` or `"inbox:email"`, or whose `source` indicates Slack/email/GitHub/Calendar (except `"duty:*"`), route to `"outside-text"`; adapters that cannot enforce a tight tool allowlist (`antigravity`, `opencode`, `command`) claim and immediately report `needs-input` with an explanatory note and question instead of launching the harness.
- `boards`: 1 to 100 distinct keys, each matching `[a-z][a-z0-9]{1,19}`. A named board that is not on the server is noted once per absence (`board.skipped` `board-missing`) and served once it exists.
- `skills_dir` and `skills_dirs`: set either a single `skills_dir` (default `"skills"`) or an ordered list of 1 to 100 directories in `skills_dirs` (setting both is an error); every listed folder must exist. For a lane's skill `<name>` (defaulting to the lane's slug when omitted), the dispatcher searches each directory in order, checking `<dir>/<name>/SKILL.md` first and falling back to `<dir>/<name>.md` (the first directory with the skill wins). Skill names must be safe single-segment names (no `/` or `..`).
- `command`: 1 to 100 strings, never passed through a shell. The placeholders `{board}`, `{card}`, `{run}`, `{lane}`, `{run_dir}` and `{skill_file}` are filled in; `{{` and `}}` give literal braces; any other brace is an error. The program (the first element) must be found at start-up: a name without `/` on the `PATH` the command would get, or a path with `/`, relative to the configuration file's folder.
- Token files hold exactly one token (`kaban_` and 64 lowercase hexadecimal characters) and at most one line break. A token-shaped text anywhere else in the configuration is always an error. Every token file must be private to its owner (`chmod 600`), and the configuration file must also be `0600` whenever any token (`token_file`, `token_ref`, `reporter_token_file`, or `reporter_token_ref`) is configured; when no tokens are configured, non-`0600` config files are accepted. With a token file or secret reference named, a plain `http://` address may only be `127.0.0.1` or `localhost`, as the Kaban client's rule says (`[::1]` is refused, and `http://localhost` is always reached at `127.0.0.1`); `https://` is not limited. A reporter's token must not be the dispatcher's. None of this protects a token from the command itself: see "The same-user limit" above.
- `token_ref` and `reporter_token_ref` (mutually exclusive with `token_file` and `reporter_token_file` in the same table) accept a unified secret reference: `keychain:<service>/<account>` (macOS Keychain via `/usr/bin/security`; `service` matches `^[A-Za-z0-9._:-]+$`, `account` matches `^[A-Za-z0-9._:@/-]+$`), `file:<path>` (expands `~`, resolves relative to the configuration file's folder, enforces `0600` permissions), or `env:<VAR>` (reads from the process environment). Resolved tokens are validated against the same `kaban_` + 64-hex format and are never written to errors or logs.

The `dispatcher.started` line carries `settings`: the whole configuration with every default filled in, paths absolute, token files as paths only, and each value of a profile's `env` written `"***"`.

**One dispatcher per state folder.** At start it takes an exclusive lock on `<state_dir>/lock` and holds it until it exits; a second dispatcher on the same state folder exits with status 3 (`config.invalid`, `key` `state_dir`). `--check` takes no lock.

## What a started command gets

Which cards: a card in a lane of kind `agent` whose `runner` equals a profile's name exactly, on a served board whose workflow lists the actor under `actors.dispatcher`, whose `run` is `null` (no run in this visit to the lane, whatever the outcome of an earlier one), that is not blocked (every card it depends on is in a `done` lane), whose skill file can be read, while a slot is free. Oldest first: by board key, then card number. A refused claim is logged and never sent again for that visit (except after `blocked`). A claim that gets no answer is sent once more; if that fails too, it is given up for that sweep (`claim.given-up`) and a later sweep tries again, adopting its own run of that visit if the server did record it.

The command runs as the leader of a new process group, in the profile's `workdir` or else the run folder, with empty standard input. Its environment is minimal: only `PATH`, `HOME`, `USER`, `LOGNAME`, `SHELL`, `LANG`, every `LC_*`, `TMPDIR` and `TERM` from the dispatcher's own environment where set, then each name in the profile's `inherit_env` that is set, then the profile's `env`, then:

| Variable | Value |
| --- | --- |
| `KABAN_URL` | `server.url` without a trailing `/` |
| `KABAN_BOARD`, `KABAN_CARD`, `KABAN_RUN`, `KABAN_LANE`, `KABAN_LANE_REVISION` | the run's |
| `KABAN_RUNNER` | the profile's name |
| `KABAN_ACTOR` | the profile's `reporter` |
| `KABAN_NO_CONFIG` | always `1` (isolates spawned agents from `~/.config/databeets/config.toml` and owner Keychain credentials) |
| `KABAN_TOKEN` | the reporter's token; unset without `reporter_token_file` or `reporter_token_ref` |
| `KABAN_SKILL` | the lane's skill name; unset when none |
| `KABAN_SKILL_FILE` | absolute path of `skill.md` in the run folder |
| `KABAN_RUN_DIR` | absolute path of the run folder |
| `KABAN_BUDGET_USD` | the card's `ai_budget_usd` as a decimal; unset when none; not enforced |

These are the names the `kaban` command-line client reads, so an agent can run `kaban card show "$KABAN_CARD" --json` and `kaban run report "$KABAN_CARD" "$KABAN_RUN" done --note "..."` as it is.

The run folder is `<state_dir>/runs/<board>/<card>/<run>-<claimed>/` (`<claimed>` written as `20261128T100000Z`), mode 0700, kept after the run. It holds `run.json` (the run as claimed), `card.json` (the card with its body), `skill.md` (the skill file's bytes, empty for a lane without a skill) and `output.log` (mode 0600): standard output and standard error together, up to `output_limit` bytes, then (after a line feed when the kept bytes do not end with one) the line `[kaban-dispatcher: output truncated at <limit> bytes]`. When the command starts, the dispatcher records its run (`board`, `card`, `run`), its process group id (`pgid`), its start time as the system reports it, in seconds since the Unix epoch to the microsecond (`start_time`), and how long the command may live (`max_seconds`: `timeout` plus `kill_grace`) in `<state_dir>/processes/<board>-<card>-<run>.json` (mode 0600), outside the run folder so that the command cannot remove it by tidying its working folder; the record is removed when the run's handling ends. A record that cannot be written gives one `command.record-failed` line and the run goes on. Every folder the dispatcher makes under `state_dir` has mode 0700. The output is never copied onto the card or into the log. It is not filtered for tokens either: it stays in a folder only the user can read.

The command reports its own outcome through Kaban. The dispatcher reports `failed` itself, with a note starting `kaban-dispatcher: `, when the command ends without an outcome (`exit status <n>`, `signal <NAME>`), runs past `timeout` (`time limit`), cannot be started (`could not be started`), when the dispatcher stops (`stopped`), for its own open runs it does not hold (`restarted` at the start-up sweep, `lost track` later), and after an error of its own while it held the run (`internal error`). A report the server refuses (403, 404) is logged once (`report.refused`) and never sent again; the card stays where it is. Once a run has an outcome and its command has ended, it moves the card where the workflow's `outcomes` name, from a fresh read of the workflow, naming the run's `lane_revision`; with no lane named the card stays. A 409 for a stale visit (its body holds `card`) is `move.skipped` `card-elsewhere`; any other refusal is `move.refused` with the server's `reason`, and the card stays.

A command is ended with `SIGTERM` to its process group, then `SIGKILL` to the group if any process of it is left `kill_grace` seconds later. When the command's first process exits and others of its group are left, the group is ended the same way (`command.group-ended`). When a run ends while its command still runs (the agent reported, the owner ended it, the card was moved away), the command gets `exit_grace` seconds to exit by itself first. **Grandchildren that start their own session leave the process group and are not reached.** A dispatcher killed with `SIGKILL` leaves its commands running until it is started again: the next start reads every record left in `processes/` before its start-up sweep. A record whose run is still open and its own is left to the sweep that reports the run `failed` (the start-up sweep, or a later one if that sweep failed), which first ends a matching command (`command.stopping` `restarted`, or `lost` at a later sweep). For any other record (the run has ended, the agent reported, the owner cleared it, or the run is gone) a matching command is ended (`command.stopping` `restarted`) and the record removed. A reused process id (another start time) is left alone. A group whose first process has exited is ended only if one of its members started between `start_time` and `start_time` plus `max_seconds`; otherwise its record is dropped (`command.record-dropped`, `no-match`). A record that names the dispatcher's own process group, its own id or its parent's group is dropped as `invalid`. Without a next start, or for a grandchild in its own session, a process may have to be ended by hand.

## The log

One JSON object per line on standard error, also appended to `log_file` when set. Every line has `at` (UTC, `YYYY-MM-DDTHH:MM:SS.mmmZ`), `level` (`info`, `warn`, `error`), `event`, `board`, `card`, `run` (or `null`) and `message` (text for people, not a contract), plus the keys of its event. Every character outside printable ASCII is written as a JSON `\u` escape, so a line is printable ASCII only, and nothing but such lines ever reaches standard error. Any `kaban_` followed by 64 hexadecimal characters is written `kaban_[hidden]`. A read the server refuses for a reason that is not passing trouble (passing trouble being no connection, no answer in time, a 5xx, 408, 429, or an answer that is not JSON; a 404 keeps its own meanings) gives one `request.failed` line and is not retried in that step: a sweep moves on, and a held run whose step needed the read is ended as after an internal error, its note saying the server `refused a read` with the status. If the log file cannot be written, one `log.file-failed` line goes to standard error and logging goes on there. A decision not to act (`card.skipped`, `claim.refused`) is written once per card, lane revision and reason.

| Event | Level | Extra keys |
| --- | --- | --- |
| `dispatcher.started` | info | `version`, `actor`, `pid`, `settings` |
| `dispatcher.stopping` | info, error for `internal-error` | `reason` (`signal`, `token-refused`, `internal-error`), `signal` |
| `dispatcher.stopped` | info | `exit_status` |
| `usage.error` | error | |
| `config.invalid` | error | `key` |
| `config.unknown_key` | warn | `key` |
| `server.reachable` | info | |
| `request.failed` | warn | `method`, `path`, `status`, `retry_in` |
| `token.refused` | error | `method`, `path` |
| `stream.connected` | info | |
| `stream.lost` | warn | `reason` (`closed`, `error`, `silent`) |
| `sweep.started` | info | `trigger` (`start`, `reconnect`, `interval`, `slot-free`, `workflow-replaced`, `done-lane`) |
| `sweep.finished` | info | `claimed` |
| `sweep.failed` | warn | |
| `board.dropped` | info | |
| `board.skipped` | warn | `reason` (`not-dispatcher`, `board-missing`) |
| `card.skipped` | info | `lane`, `lane_revision`, `runner`, `skill`, `reason` (`has-run`, `blocked`, `no-slot`, `skill-missing`) |
| `run.claimed` | info | `lane`, `lane_revision`, `runner`, `skill`, `reporter`, `adopted` |
| `claim.refused` | info for 409, else warn | `lane`, `lane_revision`, `status`, `reason` |
| `command.started` | info | `pid`, `command`, `workdir`, `run_dir` |
| `command.start-failed` | error | |
| `run.running` | info | |
| `command.stopping` | info | `reason` (`timeout`, `run-ended`, `dispatcher-stopping`, `restarted`, `lost`), `pid` |
| `command.group-ended` | info | `pid` |
| `command.record-failed` | warn | |
| `command.record-dropped` | warn | `reason` (`no-match`, `invalid`) |
| `command.start-cancelled` | warn | |
| `command.killed` | warn | |
| `output.truncated` | info | `limit` |
| `command.ended` | info | `exit_status`, `signal`, `seconds` |
| `run.ended` | info | `state`, `end_reason`, `ended_by` |
| `run.reported` | info | `state`, `reason` (`adapter-result`, `no-outcome`, `signal`, `timeout`, `start-failed`, `stopped`, `restarted`, `lost`, `internal-error`, `read-refused`) |
| `run.internal-error` | error | `error_type`, `error` |
| `run.stalled` | warn | `idle_seconds`, `elapsed_seconds`, `last_step` |
| `run.recovered` | info | `elapsed_seconds`, `last_step` |
| `report.refused` | info for `run-ended`, else warn | `status`, `reason` |
| `run.unreported` | error | |
| `card.moved` | info | `outcome`, `from`, `to` |
| `move.skipped` | info | `outcome`, `reason` (`no-target`, `card-moved`, `card-elsewhere`, `board-deleted`) |
| `move.refused` | warn | `outcome`, `to`, `status`, `reason` (the server's, or `null`) |
| `check.ok` | info | `subject` |
| `check.problem` | error | `subject`, `lane`, `reason` (`not-dispatcher`, `skill-missing`, `reporter-token-missing`) |
| `check.note` | info | `subject`, `profile`, `reason` (`profile-unused`, `board-missing`, `reporter-token-missing`) |
| `claim.given-up` | warn | `lane`, `lane_revision` |
| `log.file-failed` | error | `path` |

## Headless Claude Code adapter

A profile may set `adapter = "claude"` (default is `"command"`). In `"claude"` mode:

- `command` is optional and defaults to `["claude"]` (it may still be overridden with a custom wrapper or executable).
- The dispatcher runs Claude non-interactively with `-p`, `--output-format json`, `--no-session-persistence`, `--add-dir <run_dir>`, and `--append-system-prompt`, saving stdout to `<run_dir>/claude-result.json` while keeping combined stdout/stderr logs in `<run_dir>/output.log`.
- Optional Claude profile keys (rejected on `adapter = "command"` profiles):
  - `model`: passed to `--model`.
  - `effort`: `low`, `medium`, `high`, `xhigh`, or `max` (`--effort`).
  - `permission_mode`: `acceptEdits`, `auto`, `bypassPermissions`, `dontAsk`, or `plan` (`--permission-mode`).
  - `allowed_tools`: list of tool patterns passed via `--allowedTools`.
  - `max_budget_usd`: fallback USD cap (`> 0`, `<= 100000`) when a card has no `ai_budget_usd` (`--max-budget-usd`).
  - `repos_dir`: base folder for safely resolving a card's `repo` (`owner/name`, `name`, or one level deeper under `repos_dir`, rejecting path traversal and ambiguous matches).
  - `repos`: optional `[profiles.<name>.repos]` map from a card's `repo` string to a local git repository path.
  - `worktree`: boolean (default `true`); when a git repository is resolved, creates an isolated git worktree under `<state_dir>/worktrees/<board>-<card>-<run>` on branch `kaban/<board>/<card>/<run>` (or `kaban/<board>/<card>/<change>-<run>` when the card names a `change`) and writes `<run_dir>/worktree.json`.
  - `base_branch`: base ref for new worktrees (default `"HEAD"`).
  - `cleanup_worktree`: `"on-done"` (default; removes the checked-out worktree directory when the run ends `done` and `git status --porcelain` is clean, keeping the branch), `"always"` (removes the worktree directory on any end, keeping branches with commits), or `"never"`.
- If the agent already reported a terminal outcome itself (such as `needs-input` with a `question`, or `done`), the dispatcher respects that report. Otherwise it parses `<run_dir>/claude-result.json`, appends a worktree branch and `git diff --stat` summary footer (when a worktree was used, preserving the footer within the 4,000-character note cap), reports `done` or `failed` along with `total_cost_usd` (`cost_usd`), and moves the card per workflow `outcomes`.

```toml
[profiles.claude-coder]
adapter = "claude"
reporter = "agent:claude-coder"
reporter_token_file = "claude-coder.token"
model = "claude-sonnet-4-6"
effort = "high"
permission_mode = "acceptEdits"
allowed_tools = ["Read", "Edit", "Write", "Bash(git *)"]
max_budget_usd = 5.0
repos_dir = "../repos"
worktree = true
base_branch = "HEAD"
cleanup_worktree = "on-done"
timeout = 3600
max_parallel = 2

[profiles.claude-coder.repos]
"org/project" = "../repos/project"
```

## Headless Antigravity adapter

A profile may set `adapter = "antigravity"` (default is `"command"`). In `"antigravity"` mode:

- `command` is optional and defaults to `["agy"]` (it may still be overridden with a custom wrapper or executable).
- The dispatcher runs `agy` non-interactively with `-p` (combining operational/worktree instructions with the card/skill prompt), `--output-format stream-json`, and `--add-dir <run_dir>`, streaming live NDJSON events (`init`, `step_update`, `result`) to `<run_dir>/output.log` and `<run_dir>/antigravity-result.json` while capturing the final `result` event directly from the stdout stream so truncation never loses it.
- Optional Antigravity profile keys (rejected on `adapter = "command"` profiles; `mode` and `sandbox` are Antigravity-only, `skip_permissions` is supported on `adapter = "antigravity"` and `adapter = "opencode"`, while Claude-only and OpenCode-only keys are rejected on `adapter = "antigravity"`):
  - `model`: passed to `--model`.
  - `effort`: `low`, `medium`, `high`, `xhigh`, or `max` (`--effort`).
  - `mode`: `accept-edits`, `auto`, or `plan` (`--mode`).
  - `sandbox`: boolean (default `false`); passes `--sandbox` when `true`.
  - `skip_permissions`: boolean (default `false`); passes `--dangerously-skip-permissions` when `true`.
  - `repos_dir`: base folder for safely resolving a card's `repo` (`owner/name`, `name`, or one level deeper under `repos_dir`, rejecting path traversal and ambiguous matches).
  - `repos`: optional `[profiles.<name>.repos]` map from a card's `repo` string to a local git repository path.
  - `worktree`: boolean (default `true`); creates an isolated git worktree and writes `<run_dir>/worktree.json` using the same layout and branch rules as the Claude adapter.
  - `base_branch`: base ref for new worktrees (default `"HEAD"`).
  - `cleanup_worktree`: `"on-done"` (default), `"always"`, or `"never"`.
- If the agent already reported a terminal outcome itself (such as `needs-input` with a `question`, or `done`), the dispatcher respects that report. Otherwise it reads the streamed `result` event (falling back to `<run_dir>/antigravity-result.json`, supporting both `stream-json` NDJSON and legacy single-object JSON): exit status `0` with `"status": "SUCCESS"` reports `done` with the sanitized `response` (unless `denied_actions` is non-empty and `response` is empty, which reports `failed`); any non-zero exit or non-`SUCCESS` status reports `failed` with the sanitized `error` (or `response`), falling back to the standard exit cause when stdout holds no valid JSON result. When a worktree was used, a branch and `git diff --stat` summary footer is appended within the 4,000-character note cap.

```toml
[profiles.agy-coder]
adapter = "antigravity"
reporter = "agent:agy-coder"
reporter_token_file = "agy-coder.token"
model = "gemini-3-pro"
effort = "high"
mode = "auto"
sandbox = false
skip_permissions = false
repos_dir = "../repos"
worktree = true
base_branch = "HEAD"
cleanup_worktree = "on-done"
timeout = 3600
max_parallel = 2

[profiles.agy-coder.repos]
"org/project" = "../repos/project"
```

## Headless OpenCode adapter

A profile may set `adapter = "opencode"` (default is `"command"`). In `"opencode"` mode:

- `command` is optional and defaults to `["opencode"]` (it may still be overridden with a custom wrapper or executable).
- The dispatcher runs OpenCode v2 non-interactively with `run`, `--standalone` (or `--server <server_url>` when `server_url` is set), `--archived`, `--format json`, `--title <board>/<card> (<lane> <run>)`, and `-- <prompt>` (combining operational/worktree instructions with the card/skill prompt). It sets `PWD` in the child environment to the resolved working directory (such as the isolated git worktree) alongside `cwd`, streams live NDJSON events (`step_start`, `tool_use`, `text`, `step_finish`, `retry`, `background_wait`, `error`) to `<run_dir>/output.log` and `<run_dir>/opencode-result.jsonl`, and accumulates step activity, assistant text, and USD cost directly from stdout so log truncation never loses them.
- Optional OpenCode profile keys (rejected on `adapter = "command"` profiles; `agent` and `server_url` are OpenCode-only, `skip_permissions` is supported on `adapter = "opencode"` and `adapter = "antigravity"`, while Claude-only and Antigravity-only keys are rejected on `adapter = "opencode"`):
  - `model`: passed to `-m` (`provider/model` or `provider/model#variant`).
  - `effort`: `low`, `medium`, `high`, `xhigh`, or `max`; when `model` is set and does not already include `#`, passed as `-m <model>#<effort>`.
  - `agent`: optional built-in or custom OpenCode agent id (such as `"build"` or `"plan"`), passed to `--agent`.
  - `skip_permissions`: boolean (default `false`); passes `--auto` when `true` to auto-approve permissions in headless mode.
  - `server_url`: optional `http(s)://host[:port][/]` URL of a running OpenCode server; passes `--server <server_url>` instead of `--standalone`.
  - `repos_dir`: base folder for safely resolving a card's `repo` (`owner/name`, `name`, or one level deeper under `repos_dir`, rejecting path traversal and ambiguous matches).
  - `repos`: optional `[profiles.<name>.repos]` map from a card's `repo` string to a local git repository path.
  - `worktree`: boolean (default `true`); creates an isolated git worktree and writes `<run_dir>/worktree.json` using the same layout and branch rules as the Claude adapter.
  - `base_branch`: base ref for new worktrees (default `"HEAD"`).
  - `cleanup_worktree`: `"on-done"` (default), `"always"`, or `"never"`.
- If the agent already reported a terminal outcome itself (such as `needs-input` with a `question`, or `done`), the dispatcher respects that report. Otherwise it reads the streamed NDJSON summary (falling back to `<run_dir>/opencode-result.jsonl`): exit status `0` with no `error` event and final `step_finish` reason not in `("error", "content-filter")` reports `done` with the sanitized assistant text and summed `step_finish` cost (`cost_usd`); any non-zero exit, `error` event, or failed `step_finish` reason reports `failed` with the sanitized error or text (preserving accumulated `cost_usd`), falling back to the standard exit cause when stdout holds no recognized OpenCode JSON events. When a worktree was used, a branch and `git diff --stat` summary footer is appended within the 4,000-character note cap.

```toml
[profiles.opencode-coder]
adapter = "opencode"
reporter = "agent:opencode-coder"
reporter_token_file = "opencode-coder.token"
model = "anthropic/claude-sonnet-4-6"
effort = "high"
agent = "build"
skip_permissions = true
repos_dir = "../repos"
worktree = true
base_branch = "HEAD"
cleanup_worktree = "on-done"
timeout = 3600
max_parallel = 2

[profiles.opencode-coder.repos]
"org/project" = "../repos/project"
```

## Headless Pi adapter

A profile may set `adapter = "pi"` (default is `"command"`). In `"pi"` mode:

- `command` is optional and defaults to `["pi"]` (if `pi` is installed at `~/.local/bin/pi`, ensure `~/.local/bin` is on `PATH` or set `command = ["/Users/<you>/.local/bin/pi"]`, or a custom wrapper).
- The dispatcher runs Pi non-interactively with `--mode json`, `--no-session`, `--append-system-prompt <system_context>`, and `-- <prompt>` (guaranteed not to start with `@`, avoiding Pi's `@file` attachment prefix). It runs directly in the resolved working directory (such as the isolated git worktree), streams live NDJSON events (`session`, `agent_start`, `turn_start`, `tool_execution_start`, `message_end`, `agent_settled`, `auto_retry_start`, `auto_retry_end`, `compaction_start`, etc.) to `<run_dir>/output.log` and `<run_dir>/pi-result.jsonl`, and accumulates turn/tool step activity, assistant text, and USD cost directly from stdout so log truncation never loses them.
- Optional Pi profile keys (rejected on `adapter = "command"` profiles; `provider`, `offline`, and `approve` are Pi-only, `allowed_tools` is supported on `adapter = "pi"` and `adapter = "claude"`, while Claude-only, Antigravity-only, and OpenCode-only keys are rejected on `adapter = "pi"`):
  - `provider`: optional provider name passed to `--provider` (requires `model` to be set).
  - `model`: passed to `--model` (exact ID, fuzzy ID/name, or `provider/id`).
  - `effort`: `off`, `minimal`, `low`, `medium`, `high`, `xhigh`, or `max` (passed to `--thinking`).
  - `allowed_tools`: list of Pi tool names comma-joined for `--tools` (for example `["read", "grep", "find", "ls"]` for a read-only planner profile).
  - `offline`: boolean (default `false`); passes `--offline` when `true` to skip startup catalog/version network checks (useful for local LLM servers).
  - `approve`: boolean (default `false`); passes `--approve` when `true` to allow project `.pi/` resources in headless mode without prompting.
  - `repos_dir`: base folder for safely resolving a card's `repo` (`owner/name`, `name`, or one level deeper under `repos_dir`, rejecting path traversal and ambiguous matches).
  - `repos`: optional `[profiles.<name>.repos]` map from a card's `repo` string to a local git repository path.
  - `worktree`: boolean (default `true`); creates an isolated git worktree and writes `<run_dir>/worktree.json` using the same layout and branch rules as the Claude adapter.
  - `base_branch`: base ref for new worktrees (default `"HEAD"`).
  - `cleanup_worktree`: `"on-done"` (default), `"always"`, or `"never"`.
- **`--mode json` exit-0 quirk handling**: Unlike `-p` text mode, `pi --mode json` returns exit status `0` even when the assistant ends with `stopReason` in `("error", "aborted", "length")`, `agent_settled.aborted` is `true`, or `auto_retry_end.success` is `false`. If the agent has not already reported a terminal outcome itself, the dispatcher inspects the streamed NDJSON summary (falling back to `<run_dir>/pi-result.jsonl`), sums `message.usage.cost.total` across assistant `message_end` events (without double-counting `turn_end`), and reports `done` only when exit status is `0`, recognized Pi events were seen, `agent_settled.aborted` is not `true`, `auto_retry_end` did not fail without recovery, and the final assistant `stopReason` is not in `("error", "aborted", "length")` (with no `errorMessage`). Otherwise it reports `failed` with the sanitized error or assistant text (preserving accumulated `cost_usd`), falling back to the standard exit cause when stdout holds no recognized Pi JSON events. When a worktree was used, a branch and `git diff --stat` summary footer is appended within the 4,000-character note cap.

```toml
[profiles.pi-local]
adapter = "pi"
reporter = "agent:pi-local"
reporter_token_file = "pi-local.token"
provider = "ollama"
model = "qwen3-coder:32b"
effort = "medium"
allowed_tools = ["read", "grep", "find", "ls"]
offline = true
approve = true
repos_dir = "../repos"
worktree = true
base_branch = "HEAD"
cleanup_worktree = "on-done"
timeout = 3600
max_parallel = 2

[profiles.pi-local.repos]
"org/project" = "../repos/project"
```

## Example profile for a generic command harness

Not exercised by any test. The program and option names are placeholders for whichever coding agent is set up to run headless:

```toml
[profiles.planner]
command = ["coding-agent", "--headless", "--prompt-file", "{skill_file}", "--add-dir", "{run_dir}"]
workdir = "../checkouts/project"
timeout = 5400
reporter = "agent:planner"
reporter_token_file = "planner.token"
env = { AGENT_MODEL = "a-model-name" }
```

with a skill file (`skills/<the lane's skill>/SKILL.md` or `skills/<the lane's skill>.md`) telling the agent to read the card with `kaban card show "$KABAN_CARD" --json`, write its results as comments, and finish with `kaban run report "$KABAN_CARD" "$KABAN_RUN" done --note "..."` (or `needs-input` or `failed`).

## How work is done here

- Requirements live as OpenSpec changes in `openspec/`. A change is approved before any code is written.
- Acceptance checks are written from the scenarios, kept apart from the implementation, before it is built.

## Setup

- Install the OpenSpec CLI, for example with Homebrew: `brew install openspec`.
- Turn off its usage telemetry before first use: `openspec config set telemetry.enabled false`, or set `OPENSPEC_TELEMETRY=0` (and `DO_NOT_TRACK=1`) when running it.

## License

[MIT](LICENSE) — Copyright (c) 2026 Dmitry Kachaev.
