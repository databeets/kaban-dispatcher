# Design notes

Why the dispatcher is built the way it is. [`README.md`](../README.md) is the contract for what it does today: configuration keys, the environment and run folder given to a command, log events, notes and exit statuses. This file holds the reasons behind that contract, the alternatives that were turned down, and what the program assumes about the Kaban server. It does not restate the README.

These notes come from the design of the first release (November 2026). The decisions keep their original numbers, because code and tests cite them: `src/kaban_dispatcher/rules.py` and `tests/test_rules.py` refer to "design decision 5". Where a later release changed a decision, the entry says so with a "Superseded" line and points to the code that now holds the rule.

## Why a separate program

Kaban stays passive by design. It owns the state and the rules, emits events, never starts an agent, holds no agent credentials and never moves a card for an outcome. Something still has to do the work between lanes: notice a card entering an `agent` lane, start an agent, and make the move the workflow names once the agent reports. That is the dispatcher, a client of Kaban's HTTP API and event stream like any other.

It has no model inside and no judge. An early idea had a judge step that picked the runner and decided whether work was done. It was dropped: the runner comes from the lane's `runner` and the dispatcher's own configuration, and "done" is what the agent reports.

## Goals

- At most one attempt per card and lane visit, guaranteed by the server's claim rule and never weakened by anything on the dispatcher's side.
- No command left running, and no run of its own left open, after a stop; no run of its own left open after a restart.
- A contract that a rewrite in another language can keep: configuration file, command line, environment and run folder, log lines, exit statuses, notes.
- Every wait bounded by a setting, so tests run in seconds.
- An adapter boundary that a new harness adapter can use without touching dispatch logic.

## Non-goals

These still hold:

- no model, no judge, and no scheduling beyond oldest card first;
- no automatic retry of a failed run: a card is attempted once per lane visit;
- no budget enforcement: `ai_budget_usd` is only passed on as `KABAN_BUDGET_USD`;
- no sandbox and no set-up of remote machines (see decision 17);
- no parallel attempts in one lane;
- no handling of `waiting` lanes;
- no configuration reload and no `SIGHUP` handling;
- no cleanup or rotation of run folders, output files or the log file (git worktrees are the exception, see decision 15);
- no service files in this repository;
- no ownership of a command across a dispatcher crash, beyond ending it at the next start (decision 7);
- no protection of anything from the command, which runs as the dispatcher's user (decision 17).

## What the dispatcher assumes about the Kaban server

The server is a separate project. The dispatcher depends only on its HTTP API and event stream.

**Requests it makes** (`src/kaban_dispatcher/api.py`, `stream.py`): `GET /api/v1/boards`; `GET /api/v1/whoami`; per board `GET .../workflow` and `GET .../cards`; per card `GET .../cards/<id>` (for the body), `POST .../cards/<id>/move` naming `lane_revision`, and `PUT .../cards/<id>/eta`; per run `POST .../cards/<id>/runs` (the claim), `GET .../runs/<run>` and `POST .../runs/<run>/report`; and the stream `GET /api/v1/events/stream`, never filtered and sent without `Authorization`.

**Requests it deliberately does not make:** `GET .../cards/<id>/runs` and `GET .../boards/<b>/open-runs`. Each card in the card list carries `run`, the run of its current lane visit (open or ended) or `null`, so one card list per board gives a sweep everything it needs: candidates, its own lost runs and outcomes to catch up on.

**Facts of the contract the design relies on:**

- A card has at most one run per `lane_revision`. A move out of a lane ends its open run, so an open run is always the current visit's.
- The card list does not say whether a card is blocked (see decision 5).
- The stream has no `Last-Event-ID` replay, so a sweep follows every reconnect.
- The stream carries `stream.ping` every few seconds, which tells a quiet stream from a dead one. `card.commented` and unknown event types are ignored without a log line.
- A run records only `claimed_by`, so nothing on the server can tell two dispatchers that share an actor name apart. Each dispatcher needs its own actor.
- A run can end `failed` with `end_reason` `card-moved` while the card stays in its lane, when the move that ended the run failed to write the card. The dispatcher then makes no move.
- A workflow replacement can turn an `agent` lane into another kind while a run is open. The run stays open and reportable, and its lane then names no outcomes (`move.skipped` `no-target`).
- The server refuses to delete a board while any of its runs is `claimed` or `running`; afterwards the board answers 404 and its key is free at once. Card ids are never reused across boards.

**409 answers and what they mean here:**

| Request | Answer | Meaning to the dispatcher |
| --- | --- | --- |
| claim | `reason` `run-exists` | The visit already has a run, carried in the body as `run`. If that run is its own, `claimed`, and never started, it is adopted (its own earlier claim whose answer was lost). Anything else is `claim.refused`. |
| claim | `reason` `blocked` | The server's view of dependencies is the final word. The visit is taken out of `attempted`, so a later sweep may claim again. |
| report | `reason` `run-ended` | Someone ended the run meanwhile. The run is read again; nothing more is sent. |
| move | body with `card`, no `reason` | A stale `lane_revision`: the card has left the visit the run belonged to. Logged `move.skipped` `card-elsewhere`. `reason` `lane-revision` is taken the same way, should the server add it. |
| move | any other 409 (`file-changed`, no transition allows the move) | `move.refused` with the server's `reason` or `null`. The card stays where it is; a refused transition is a workflow problem a person must see. |

**`whoami`:** 401 ends the start with exit 5. `{"identity": false}` passes, and a configured token is then unused. `{"identity": true, "actor": ...}` naming another actor is a configuration error (exit 3) naming both actors. Any other answer, a 503 included (the server answers 503 while its own tokens file is unusable), counts as not reaching the server: retried within `start_timeout`, then exit 4. A server without `whoami` therefore fails the start with exit 4 and a `request.failed` line naming the path.

## Decisions

### 1. The contract

The configuration file, command line, environment and run folder, log lines, exit statuses and notes are the contract; a rewrite must keep them, and the README states their current form. A rewrite may change freely the `message` texts, the order of keys in a line, the module layout, how concurrency is done and how output is capped, as long as the stated bounds hold.

The reasons behind its parts:

- **TOML for the configuration.** A standard format with comments, typed numbers and lists, readable in every language, and in the standard library. YAML was rejected for its implicit typing; JSON for having no comments.
- **Relative paths from the configuration file's folder,** so a configuration folder (skills, token files, state) moves as a whole, whatever the working directory.
- **A JSON Lines log on standard error.** One line per decision, which a program parses without a custom grammar and a person can still read; `message` is the sentence for people. Rejected: logfmt (`key=value`), because quoting rules differ between tools and nested values such as `settings` and `command` have no good form. Standard output carries only `--help` and `--version`, so everything the program says is in one place.
- **A printable-ASCII log.** Text from the board, such as a lane's skill name, must not change how a terminal shows the log, so every other character is a `\u` escape.
- **Exit statuses 0 to 6,** each a different thing for a person or a supervisor to fix.
- **Tokens read only from files named in the configuration,** never from the dispatcher's environment, and any token-shaped text inside the configuration is refused. Superseded in part: `token_ref` and `reporter_token_ref` (`src/kaban_dispatcher/tokens.py`) also accept `keychain:` and `env:` references, so a token can now come from an environment variable when the configuration names it.
- **No local state file of claimed runs.** The server's runs, filtered by `claimed_by`, already say which runs are the dispatcher's, and a local file could disagree with them after a crash. (The ETA history in `eta.py` is a local file, but it holds run durations, not claims.)
- **A minimal environment for the command.** A secret in the dispatcher's environment must not reach an agent unless a profile names it in `inherit_env`. Inherited `KABAN_` variables are always dropped, because the Kaban client refuses to run when both `KABAN_TOKEN` and `KABAN_TOKEN_FILE` are set.
- **The process record lives under `state_dir/processes/`, outside the run folder.** The command owns its working folder, which is the run folder by default, and could delete or forge a record kept there. The record is opened without following a symbolic link, and it names its own board, card and run, so its file name is never parsed (card ids may hold `-`).
- **The start time answers a reused process id.** A record matches a live process only when that process's start time equals the recorded one, so an unrelated process that got the same id is left alone. Whole seconds are not enough, since a process started in the same second would match: the time is read to the finest unit the system gives (microseconds on macOS, clock ticks on Linux, whole seconds through `ps` elsewhere; `process.py`).
- **The `max_seconds` window.** When the group's leader has exited but the group still has members (the leader exited while no dispatcher watched), there is no leader to compare. The group is ended only if a member started within `start_time` to `start_time + max_seconds`, where `max_seconds` is the profile's `timeout` plus `kill_grace` at the start. Storing it in the record lets a record be judged without its run or its profile. A `pgid` that is not above 1, or names the dispatcher's own process, its group or its parent's group, is never signalled.
- **A lock on `state_dir`.** Two dispatchers on one state directory would end each other's commands at start-up and share run folders.
- **Notes start with `kaban-dispatcher: `,** so a person reading the card sees who wrote it and a test can match the phrase.
- **The token is checked at start with `whoami`,** so a wrong token stops the start, not the first claim. `--check` makes the same request and sends no write at all.

Superseded parts of the original contract:

- **The configuration file is `--config` or `kaban-dispatcher.toml`.** Superseded by a lookup in steps: `--config`, then `KABAN_DISPATCHER_CONFIG`, then shared configuration folders, then `kaban-dispatcher.toml` (`default_config_path` in `cli.py`).
- **Only `token_file`.** Superseded by `token_ref` and `reporter_token_ref` as alternatives (`config.py`).
- **Unknown configuration keys are refused.** Superseded: they get a `config.unknown_key` warning and the start goes on (`config.py`, `cli.py`).
- **`command` is required.** Superseded: optional for the `claude`, `antigravity`, `opencode` and `pi` adapters, which have a default program (`_DEFAULT_COMMANDS` in `config.py`).
- **`reporter` must differ from `actor`, and the configuration file must always be private.** Superseded: both apply only when a token is configured anywhere (`_config_uses_tokens` in `config.py`); without one, `reporter` defaults to the actor.
- **A command's arguments are exactly the profile's `command`.** Superseded: each agent adapter builds its own argument list around it, and `KABAN_NO_CONFIG=1` is always added to the environment (`adapters/`).

### 2. Structure of the program

`dispatch.py` imports no adapter except `adapters/base.py`, and `cli.py` wires in the adapter. The adapter boundary is two protocols: an `Adapter` that checks a profile at start-up and starts a run, and a `Handle` for a started command (its pid, waiting for its exit, a polite end and a forced end of its whole group, and whether any of the group is left). The time limit, grace periods and outcome handling stay in the dispatcher, so a new adapter does not touch them. The domain modules (`config.py`, `model.py`, `backoff.py`, `tokens.py`) do no I/O of the others.

Superseded: "no second adapter, no `adapter` key". There are now five adapters (`command`, `claude`, `antigravity`, `opencode`, `pi`; `ADAPTERS` in `config.py`), chosen per profile by `adapter` and routed by `adapters/router.py`.

The modules as they stand:

| Module | Job |
| --- | --- |
| `__main__.py`, `cli.py` | options, help, version, the start, exit statuses, the top-level error handler |
| `config.py` | loading and validating the configuration, the settings in effect |
| `tokens.py` | token files and secret references; keeping token-shaped text out of everything written |
| `log.py` | one JSON object per line |
| `api.py`, `errors.py` | one method per request; what can go wrong with one |
| `stream.py` | the server-sent events reader and its supervisor (decision 4) |
| `model.py` | small parsed views of the server's JSON |
| `rules.py` | the candidate rules of decision 5, as pure functions |
| `dispatch.py` | events, sweeps, claims, slots, held runs, catch-up, lost runs |
| `services.py` | what dispatch, held runs and outcome moves share |
| `start.py` | reaching the server and the identity check |
| `held_run.py` | the life of one held run (decision 6) |
| `outcomes.py` | the outcome move (decision 8) |
| `process.py`, `rundir.py` | process groups, output and exit; the run folder |
| `check.py` | `--check` |
| `backoff.py` | retry delays (decision 10) |
| `eta.py` | ETA estimates from past run durations, pushed to cards |
| `activity.py` | live activity of a run (output, steps, file times), used to spot stuck runs |
| `worktree.py` | per-card git worktrees for the agent adapters |
| `adapters/` | `base.py` (the boundary), `router.py`, and one module per adapter |

### 3. Concurrency

One `asyncio` event loop in one process. HTTP requests use the standard library's blocking client, each in a daemon thread whose result is dropped when the wait times out (`in_daemon_thread` in `api.py`). The stream runs in its own thread and hands messages to the loop. Commands are `asyncio` subprocesses, and each held run is one task. Every dispatch decision (sweeps, events, claims, slot counting) runs on the loop only, so the sets of decision 5 need no locks. Sweeps are serialised: a sweep asked for while one runs is merged into one more sweep after it.

Rejected: an `asyncio` HTTP client written by hand on `asyncio.open_connection` (clean cancellation, but chunked decoding and TLS for the stream to write); a third-party async client (a dependency, decision 9); threads for everything (shared state would need locks, and waiting for processes is cleaner on the loop).

### 4. The stream

One unfiltered stream. Its socket time limit is `stream_silence`, and any bytes reset it, so a read that times out means silence (`stream.lost` `silent`); a clean end is `closed`, anything else `error`. Pings, `card.commented` and unknown types are dropped silently. Because the stream is never filtered, a `board.deleted` never ends it. On loss the loop waits the retry delay and reconnects, and each connection asks for a sweep (`start` the first time, `reconnect` after), since the server has no replay.

### 5. At most one attempt per card and lane visit

**The rule is the server's.** A card has at most one run per `lane_revision`, and a claim for a card that has one is refused with `run-exists`. So a sweep's candidates are the cards in served lanes whose `run` is `null`, from one card list per board, with no request per card.

**On the dispatcher's side, as defence,** in-memory sets, each for one reason (`dispatch.py`):

- `attempted` (board, card, lane revision): added before a claim is sent, so a visit is not claimed twice in one process. Exceptions: the one retry after a claim without an answer, claims given up, and claims refused as `blocked`, because the dispatcher's view of dependencies may lag the server's.
- `given_up` (board, card, lane revision): a claim whose attempt and retry both met passing trouble. Passing trouble must not use up a visit, so a later sweep may claim again (one attempt and one retry per sweep). The lost-run rule skips such a visit's run, so that the later claim's `run-exists` can adopt it instead.
- `claiming` (board, card): while a claim is in flight. The lost-run rule skips these cards, so a run whose claim answer has not arrived yet is not reported lost.
- `held` (keyed by board and card): runs this process holds, from the claim's 201 or adoption until the outcome is handled. A held run's own task watches it.
- `caught_up` (board, card, run): ended runs whose outcome move has been made or tried, so a later sweep logs `has-run` for the card and makes no second move.

`attempted`, `given_up` and `caught_up` were "never removed"; they are now bounded at 10,000 entries each, oldest dropped first (`BoundedSet` in `log.py`).

**The steps for one card in a served lane** (`decide` in `rules.py`): held here, nothing; its own run, open and not held, is left to the lost-run rule; its own run, ended and not caught up, is caught up (decision 8); any other run, `has-run`; a claim in flight or already attempted, nothing; blocked, `blocked`; skill not found, `skill-missing`; no free slot, `no-slot`; stopping, nothing; otherwise claim. An event (`card.moved` into a served lane, `card.updated` with `depends_on`) reads that one card and applies the same steps.

**Why these steps:**

- **A missing skill is never claimed,** because a claim spends the lane visit: claiming and then failing would use up the visit for a configuration slip. The card is claimed once the skill appears. A skill name that is not a safe file name counts as missing, so a lane's text never reaches outside the skills folders.
- **Blocked is computed locally,** from `depends_on` and the lane kinds of the dependencies, because the card list does not carry it. The server's `blocked` refusal is still the guard; a disagreement costs one refused claim. A board is swept when one of its cards enters a `done` lane, and a card is looked at again when its `depends_on` is edited.
- **A claim without an answer** is sent once more after `retry_initial`. A lost answer must neither start a second attempt nor waste the first: a `run-exists` whose run is its own, `claimed` and never started, is adopted.
- **Lost runs.** At every sweep, on every board the server lists, a run of its own that is open, not held and not in flight is reported `failed` (`restarted` at the start-up sweep, `lost` later). One rule covers a restart and a claim whose answer was lost, and it only ever touches runs whose `claimed_by` is its own actor.
- **A decision not to act** (`card.skipped`, `claim.refused`) is logged once per card, lane revision and reason, because sweeps repeat and the log must stay readable.
- Candidates are taken in board key order, then card number: oldest first, and deterministic.

Superseded: "a lane is served only when its `runner` equals a profile name". The runner may now come from a per-card-type route on the lane, falls back to `default_runner` when the lane's runner is missing or names no profile, and a card holding outside text is re-routed to the `outside-text` profile when one exists (`resolve_card_target` in `rules.py`). A lane with no `skill` now uses the lane's slug as the skill name.

### 6. The life of a held run

One task per held run: read the card, write the run folder, start the command, report `running`, then watch for the first of the command's exit, the time limit, the run ending, or the stop. Then read the run; if it is still open, report `failed` with the note for the cause; then make the outcome move.

- **`exit_grace`.** When the run ends while its command still runs (the agent reported, the owner ended the run, the card moved away), the command gets `exit_grace` seconds to exit by itself before it is ended. An agent that reports and then exits must not be killed, and one working on a card that moved away must not run on until its time limit.
- **The time limit** counts from the moment the dispatcher started the process.
- **An unexpected error inside a held run is contained** in that run's task: one `run.internal-error` line, the command ended as on a stop, the run reported `failed` with the internal-error note and moved, the slot freed, and the program carries on (see decision 12).

Superseded: "the dispatcher never reports a cost or a question, and command output stays out of notes". An agent adapter can now end the run itself when the agent has not reported: it sends `cost_usd`, and the `claude` adapter puts Claude's sanitized result text into the run's note (`held_run.py`, `adapters/claude.py`). A card holding outside text, handed to an adapter that cannot enforce a tight tool list, is reported `needs-input` with a question instead of being started (`held_run.py`).

### 7. Processes

Each command starts in a new session, so it leads its own process group and is never run through a shell. Ending a command means `SIGTERM` to the group, a poll for up to `kill_grace`, then `SIGKILL`; the command's own exit is still awaited, so no zombie is left. When the first process exits and others of its group are left, the group is ended too (`command.group-ended`). Grandchildren that start their own session leave the group and are not reached; the README says so.

The output reader keeps draining the pipe after the cap and drops the rest, so a command never blocks on a full pipe. A profile's program is looked up at start-up, so a typo is found before a card is claimed.

A dispatcher killed with `SIGKILL` leaves its commands running in their own sessions. Before any sweep reports one of its own open runs that it does not hold, it ends the recorded group when the record matches (decision 1), and at every start it goes through all records, so a run that ended while no dispatcher watched does not leave its command running.

### 8. Outcomes and moves

For an ended run: `end_reason` `card-moved` means no move; otherwise the workflow is read afresh, the target is `outcomes[lane][state]`, and the move is sent once, naming the run's `lane_revision`. That condition is exactly "only if the card is still on this visit", so no card read is needed, and edits or comments between the report and the move do not lose it, while a card a person moved elsewhere is left alone.

**Catch-up:** a sweep that finds, in a served lane, a card whose run is its own and ended but not yet caught up, reads the run (the card's summary has no `end_reason`) and makes the move. Without this, a crash between an agent's report and the dispatcher's move would leave the card stuck for good, since it is never claimed again. Runs the dispatcher reports `failed`, on a stop or at a restart too, get the `failed` move like any other outcome.

### 8a. Deleted boards

Deleting a board is the owner's ordinary act, so it is dropped, not mourned: one `board.dropped` line, no more requests about it, no reconnect, no exit. A held run on it has already ended (the server refuses the delete while a run is open); its command is still ended as usual so nothing is left running, but no report, read or move is sent (`move.skipped` `board-deleted`). A 404 under a board is a delete that raced the request, logged once and dropped. A named board that does not exist is noted once per absence and served once it appears; a configuration naming a board ahead of time is not wrong. The once-only log sets are kept across a delete, which is safe because card ids are never reused.

### 9. Dependencies

No runtime dependency beyond the standard library (`dependencies = []` in `pyproject.toml`):

- TOML: `tomllib`. A third-party TOML library is needed only for writing TOML, which the dispatcher never does.
- HTTP and TLS: `http.client` in threads. Rejected: `httpx` and `aiohttp`, a dependency for what a few dozen lines do; the Kaban client has none either.
- Server-sent events: the reader of decision 4. Rejected: an SSE client library, since the format is a few lines of parsing.
- Configuration validation: hand-written, so every error carries the key path. Rejected: a schema library, whose messages and paths would become part of the contract.
- Processes and signals: `asyncio` subprocesses and `os.killpg`. Rejected: `psutil`, which would find children outside the group but adds a compiled dependency; the group is enough.
- Development only: `ruff`, `mypy`, `pytest`. Rejected: `pytest-asyncio`, one more plugin for a few tests; tests that need the loop call `asyncio.run` themselves.

### 10. Retry delays

`Backoff(initial, maximum)`: `initial`, then double, at most `maximum`, reset after a success. There is one `Backoff` per thing retried (the stream, each held run's report or read, each outcome move; `Services.backoff()` makes a new one each time), so one failing request never slows another.

**Passing trouble** is no connection, no answer within `request_timeout`, a 5xx, 408, 429, or an answer that is not JSON. It is retried for the stream, reports, the card read after a claim, the read of a run after its command ended, and an outcome move. Claims get one retry per sweep (decision 5); sweeps are not retried, since the next trigger runs a new one.

**Refusals.** A 404 keeps its meanings (decision 8a). Any other refused read is one `request.failed` line and is not retried in that step: a sweep moves on, and a held run that needed the read is ended as for an internal error. A refused report (403 or 404) is not sent again, and its run is never reported again in this process, the lost-run rule included; it does not change the exit status of a later clean stop. A 401 on any request stops the dispatcher with exit 5, since without an accepted token it can neither claim nor report.

### 11. Start, stop and check

The state directory is created after the configuration is valid, then the lock is taken, then the started line is written. `SIGTERM` and `SIGINT` set the stop flag: no new claims, held runs end their commands, report and move, and a run still not done at `stop_timeout` is logged `run.unreported` (exit 1). A second signal kills every command at once. `--check` reads only: it sends no `POST`, takes no lock and creates no folder, and its only write is to `log_file` when set.

### 12. Internal errors

Two levels. An unexpected exception in a held run's task is contained there (decision 6). Any other reaches the top-level handler in `cli.py`: `dispatcher.stopping` with `reason` `internal-error`, the stop sequence, exit 1. Both write only JSON lines, never a traceback. A crash that leaves commands running unreported is thereby limited to the process being killed from outside, which decision 7 covers at the next start.

### 13. The tests

Tests live in `tests/`: unit tests (configuration rules, placeholders, environment, token hiding, `Backoff`, the SSE parser, the candidate rules of decision 5 on parsed JSON); a stand-in Kaban server (`tests/fake_kaban.py`) that holds boards, cards and runs in memory and can drop, delay or fail chosen requests; stand-in commands (`tests/standins/`) that record what they were given and then report, exit, sleep, ignore `SIGTERM`, spawn children or flood output; program tests that run `kaban-dispatcher` as a subprocess with short timings; and an end-to-end test against a real Kaban server, skipped unless `KABAN_SERVER_CMD` names its start command. The stand-in server is this repository's own model of the API, not the server.

### 14. Quality gates

From the repository root, all exiting 0: `uv run ruff format --check .`, `uv run ruff check .`, `uv run mypy`, `uv run pytest`. `pyproject.toml` holds the settings: Python 3.14, ruff with line length 88 and the rule sets `E F W I B UP SIM`, mypy `strict` over `src` and `tests`.

### 15. Deliberately simple

The first release left these out on purpose. Still left out: retries of a failed run, priorities, budget enforcement, configuration reload, persistence of its own beyond run folders and the log, comments by the dispatcher, handling of `waiting` lanes, service files.

Superseded:

- "No second adapter, no `adapter` key": see decision 2.
- "No cost reported by the dispatcher": see decision 6.
- "No card edits by the dispatcher": it now sets each card's ETA with `PUT .../eta` (`set_card_eta` in `api.py`, called from `dispatch.py`).
- "No cleanup of anything": per-card git worktrees are removed after a run according to `cleanup_worktree` (`worktree.py`). Run folders, output files and the log are still never cleaned up.

### 16. Example profile for a real harness

The README shows one profile for a generic headless coding agent, marked untested and exercised by no test ("Example profile for a generic command harness"). Its program and option names are placeholders.

### 17. The same-user limit

The command runs as the dispatcher's user and can read whatever that user can, the dispatcher's own token and every reporter token included. The reporter token keeps an honest agent's reports apart from the dispatcher's; it is not a security boundary. The design narrows accidental leaks and stops there: private configuration and token files, process records outside any folder a command works in, a minimal environment, and no token or `env` value in the log. The README states the limit in plain words.

Rejected: running each command as a different Unix user (needs privileges and set-up outside the program; a later adapter may do it); filtering the run folder or the output file for tokens (fragile, and the files the command could read are the issue, not those it writes). The output file is kept in a folder only the user can read and is never copied anywhere.

Superseded in part: the private-file check now applies only when a token is configured (see decision 1). Newer: `KABAN_NO_CONFIG=1` keeps a started agent from picking up the owner's shared Kaban configuration and credentials.

## Latency targets

The first release's specs set these bounds. The program tests check some of them as numbers:

| Target | Checked by a test? |
| --- | --- |
| claim within 3 s of the `card.moved` event | Yes: `tests/test_dispatch.py`, `test_a_card_moved_into_the_lane_is_claimed`, asserts under 3 s from the move. |
| command started within 2 s of the claim | Yes: `tests/test_held_run.py` checks the command's start time is within 2 s of the `run.claimed` line. |
| `running` reported within 2 s of the start | No. Tests check only the order of the run's states (`claimed`, `running`, `done`). |
| outcome move within 3 s of the command's end | Not as stated. `tests/test_held_run.py` waits up to 3 s for the move after the run has ended (the agent reports before it exits), and `tests/test_outcomes.py` allows 5 s; neither measures from the command's exit. |
| a stop with nothing running exits within 2 s | Yes: `tests/test_stop.py`, `test_stop_with_nothing_running`. |

## Risks that still apply

1. Two dispatchers sharing one actor name report each other's runs `failed` as lost. Each needs its own actor; nothing on the server can tell them apart.
2. A dispatcher killed from outside leaves its commands running until it is started again. Without a next start, or for a grandchild in its own session, a process may have to be ended by hand.
3. Grandchildren that start their own session escape `killpg`.
4. Blocked is computed here as well as on the server; a disagreement costs one refused claim.
5. Each sweep reads one card list per board the server lists, served or not, for the lost-run rule; with `boards` left out it also reads every board's workflow. Acceptable for one owner's boards.
6. A request that times out leaves its thread holding a socket until the server answers or the socket time limit ends it.
7. The output file may hold a token the command printed. It stays in a folder only the user can read.
8. Without `stream.ping` on the server, a quiet stream is taken as dead every `stream_silence` seconds and reconnected, followed by a sweep: noisy but correct.

## Putting it on a board, and taking it off

- **To use it on a board:** replace the board's workflow so its `agent` lanes name a `skill` and a `runner`, `actors.dispatcher` lists the dispatcher's actor, and `outcomes` name the lanes for `done`, `needs-input` and `failed`. With identity on, create a token for the dispatcher's actor and one per reporter. Write the configuration and skills, run `kaban-dispatcher --check`, then run it.
- **To stop using it:** stop it with `SIGTERM` or Ctrl-C. Its runs end `failed` with the "stopped" note, and the cards go where `outcomes.failed` names.
- **Rollback:** nothing on the server depends on the dispatcher. Removing it leaves at most runs reported `failed`.
