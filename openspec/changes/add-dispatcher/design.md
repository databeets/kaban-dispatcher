# Design

## Context

See `proposal.md` for why and what, and the seven specs for behaviour. This is a new repository with no code. What shapes the approach:

- **The Kaban server** is a separate project. The dispatcher consumes its specs as they will stand once `add-board-workflows`, `add-actor-identity`, `add-card-comments`, `add-runs` (with its amendment for the dispatcher: one run per lane visit, the card's `run` as the visit's run, a move conditional on `lane_revision`, and `GET /api/v1/whoami`), `add-stream-ping` and `add-board-delete` (an owner deletes a board whole, refused while any of its runs is `claimed` or `running`; one `board.deleted` event; 404 for the board afterwards; the key free again at once) are archived. What it uses:
  - `GET /api/v1/boards`, `GET .../boards/<b>/workflow` (lanes with `kind`, `skill`, `runner`; `actors`; `outcomes`), `GET .../cards` (with `lane_revision`, `depends_on`, and `run`: `null` or the current visit's run as `id`, `state`, `runner`, `claimed_by`, `claimed`, `started`, `ended`), `GET .../cards/<id>` (with `body`), `POST .../cards/<id>/move` (with `lane_revision`);
  - runs: `POST .../cards/<id>/runs` (claim; 409 `run-exists` carries the visit's `run`), `GET .../runs/<run>`, `POST .../runs/<run>/report`, and the 409 `reason` values;
  - the stream `GET /api/v1/events/stream` with `card.moved`, `card.updated`, `workflow.replaced`, `run.changed`, `board.deleted` and `stream.ping`;
  - identity: `GET /api/v1/whoami`, `Authorization: Bearer` on writes, and the client's `KABAN_URL`, `KABAN_BOARD`, `KABAN_ACTOR` and `KABAN_TOKEN`.
- **It does not use** `GET .../cards/<id>/runs` or `GET .../boards/<b>/open-runs`: the card lists carry everything a sweep needs.
- **The command-line client** `kaban` is what an agent inside a harness uses (`kaban card show`, `kaban run report`). It refuses to run when both `KABAN_TOKEN` and `KABAN_TOKEN_FILE` are set, so the command's environment must be clean of inherited `KABAN_` settings; the command gets a minimal environment (decision 1).
- **The server's amended contract** also says: a run can end `failed` with `end_reason` `card-moved` while the card stays in its lane (the move's card write failed); a workflow replacement can turn an agent lane into another kind while a run is open (the run stays open and reportable, and the lane then names no outcomes); `whoami` answers 503 while the server's tokens file is unusable; the stream carries `card.commented` and `stream.ping`; a stale `lane_revision` on a move answers 409 `{"error", "card"}` without `reason`, while a move refused by the runs file answers 409 with `reason` `file-changed`; the server takes a lock in its own data directory (no effect here).
- **AGENTS.md:** the configuration, command line, environment given to a command, log format and exit statuses stay free of anything Python-specific; checks live in `kaban-checks` and are never shown to the builder.
- **The stack** is Python 3.14 with `uv`, as for the Kaban server and client, with the same quality gates.

## Goals / Non-Goals

**Goals:**

- At most one attempt per card and lane visit, guaranteed by the server's claim rule and never weakened by anything on the dispatcher's side.
- No command left running, and no run of its own left open, after a stop; no run of its own left open after a restart.
- A contract a rewrite in another language can keep: configuration file, command line, environment and run folder, log lines, exit statuses, notes.
- Every wait bounded by a setting, so checks run in seconds.
- An adapter boundary that a second harness adapter can use without touching dispatch logic.

**Non-Goals:**

- Any model, judge, scheduling policy beyond oldest first, retries, budgets, sandboxes, remote set-up, more adapters, parallel attempts in one lane, watchers for `waiting` lanes, a background service (proposal, Impact).
- Owning a command across a dispatcher crash, beyond ending it at the next start (decision 7).
- Protecting anything from the command: it runs as the dispatcher's user (decision 17).
- Hot reload of the configuration.
- Cleaning up run folders.

## Decisions

### 1. The contract

These are the contract; a rewrite must keep them.

**Command line:** `kaban-dispatcher [--config <file>] [--check]`, `--help`, `--version`. Default file `kaban-dispatcher.toml` in the working directory.

**Exit statuses:**

| Status | Meaning |
| --- | --- |
| 0 | clean stop (every run held was reported or had ended); clean `--check`; `--help`, `--version` |
| 1 | stopped with at least one run left unreported at the stop deadline, or an internal error outside a held run (decision 12); a refused report (403, 404) does not count |
| 2 | usage error |
| 3 | configuration error, including a token whose actor is not `actor`, a configuration or token file the group or others may read or write, and a state directory locked by another dispatcher |
| 4 | server not reached at start (or by `--check`) |
| 5 | token refused (401), at start or later; it wins over 1 |
| 6 | `--check` found a problem on the server's side |

**Configuration file** (TOML 1.0; relative paths from the file's folder):

```toml
actor = "dispatcher"            # required
boards = ["factory"]            # optional; left out: every board
state_dir = "state"             # run folders and the file `lock`; created with mode 0700
skills_dir = "skills"           # must exist; skill <name> is <skills_dir>/<name>.md
max_runs = 4                    # 1..64, runs in progress in all
log_file = "dispatcher.log"     # optional; lines appended

[server]
url = "http://127.0.0.1:4100"   # http(s)://host[:port][/]; with a token, http:// only to 127.0.0.1 or localhost
token_file = "dispatcher.token" # optional; needed with identity on

[timing]                        # seconds; integer or decimal
sweep_interval = 30             # 0.1..86400
stream_silence = 15             # 1..3600
request_timeout = 10            # 0.1..300
retry_initial = 1               # 0.05..60
retry_max = 30                  # retry_initial..3600
start_timeout = 30              # 0..3600
kill_grace = 10                 # 0.1..600, below stop_timeout
exit_grace = 30                 # 0..3600
stop_timeout = 30               # 1..3600

[profiles.planner]              # name = a lane's runner
command = ["harness", "--card", "{card}", "--skill", "{skill_file}"]  # required
reporter = "agent:planner"      # required, not the actor
reporter_token_file = "planner.token"  # optional
workdir = "work"                # optional; default: the run folder
timeout = 3600                  # 0.1..604800
max_parallel = 1                # 1..64
output_limit = 1048576          # bytes, 1024..1073741824
env = { HARNESS_MODE = "plan" } # optional; names not starting with KABAN_
inherit_env = ["SSH_AUTH_SOCK"] # optional; names passed on from the dispatcher's environment, not KABAN_*
```

The configuration file and every token file must have no group or other permission bits for reading or writing (configuration error naming the file). A `url` of `http://` with a token file named may only name `127.0.0.1` or `localhost` (not `[::1]`), the Kaban client's rule (`cli-basics`, "No token in clear text to another host"); `http://localhost` then connects to `127.0.0.1` only. `https://` is not limited.

Placeholders: `{board}`, `{card}`, `{run}`, `{lane}`, `{run_dir}`, `{skill_file}`, `{{`, `}}`.

**Environment of a command:** only `PATH`, `HOME`, `USER`, `LOGNAME`, `SHELL`, `LANG`, every `LC_*`, `TMPDIR` and `TERM` from the dispatcher's environment where set; then each `inherit_env` name the dispatcher's environment sets; then `env`; then:

| Variable | Value |
| --- | --- |
| `KABAN_URL` | `server.url` without a trailing `/` |
| `KABAN_BOARD`, `KABAN_CARD`, `KABAN_RUN`, `KABAN_LANE`, `KABAN_LANE_REVISION` | the run's |
| `KABAN_RUNNER` | the profile's name |
| `KABAN_ACTOR` | the profile's `reporter` |
| `KABAN_TOKEN` | the reporter's token; unset without `reporter_token_file` |
| `KABAN_SKILL` | the lane's skill name; unset when none |
| `KABAN_SKILL_FILE` | absolute path of `skill.md` in the run folder |
| `KABAN_RUN_DIR` | absolute path of the run folder |
| `KABAN_BUDGET_USD` | the card's `ai_budget_usd` as a decimal; unset when none |

**Run folder:** `<state_dir>/runs/<board>/<card>/<run>-<claimed>/` (`<claimed>` as `20261128T100000Z`), mode 0700, holding `run.json`, `card.json`, `skill.md` and `output.log` (mode 0600). Every folder the dispatcher creates under `state_dir` (`runs`, `runs/<board>`, `runs/<board>/<card>`, the run folder, `processes`) has mode 0700.

**Process record:** `<state_dir>/processes/<board>-<card>-<run>.json` (mode 0600), kept apart from the run folder so a command cannot remove or forge it by changing its own working folder; written when the command is started, removed when the run's handling ends, opened without following a symbolic link (`O_NOFOLLOW`). It holds `{"board", "card", "run", "pgid", "start_time", "max_seconds"}`: `start_time` is the start time as the operating system reports it, to the finest unit it gives (microseconds where the system has them, as the process information interfaces of macOS and Linux do; whole seconds are not enough, since an unrelated process started in the same second would match), written as decimal seconds since the Unix epoch so that it can be compared for equality and for order; `max_seconds` is the profile's `timeout` plus `kill_grace` at the start, so a record can be judged without its run or profile. The record names its run, so the file name is never parsed (card ids may hold `-`). A failure to write it is one `command.record-failed` line at `warn`, and the run goes on. From the start of the process to the written record, the run's task is not cancelled without the command being ended (the start and the write are shielded from cancellation, and an error between them ends the command); a cancel that ends the new group there is one `command.start-cancelled` line at `warn`.

**Records at start:** after the identity check and before the start-up sweep, every record in `processes/` is read and its run read with `GET .../runs/<run>`. Open and its own: left to the sweep (end, then report, decision 7). Ended, another's, or gone (404, or any other refusal of that read): the recorded process is ended when alive and matching (`command.stopping` `restarted`) and the record removed; a catch-up move of an ended run of its own then follows at the sweep as usual. Passing trouble: the record is kept and tried again at the next sweep.

**When a record matches:** a process with id `pgid` alive with a start time equal to `start_time`; or no such process but the group `pgid` has a member whose start time lies in `[start_time, start_time + max_seconds]`. A group whose members all started outside that window is left alone, and the record removed with `command.record-dropped` (`reason` `no-match`). A `pgid` that is not an integer above 1, or equals the dispatcher's own process group, its own process id or its parent's process group, is invalid: no signal, the record removed with `command.record-dropped` (`reason` `invalid`). Standard input is empty; standard output and standard error go together to `output.log`, capped at `output_limit`, then a line feed when the kept bytes do not end with one, `[kaban-dispatcher: output truncated at <limit> bytes]` and a line feed.

**Lock:** `<state_dir>/lock`, an exclusive advisory lock (`flock` with `LOCK_EX | LOCK_NB`) taken after the configuration is valid and before the started line, held until exit; held by another process: `config.invalid` with `key` `state_dir`, exit 3. `--check` takes none.

**Log:** JSON Lines on standard error, also appended to `log_file` (in `--check` too, creating the file but no folder). Every character outside U+0020 to U+007E is written as a `\u` escape (`ensure_ascii`), so a line holds only printable ASCII. Nothing else is ever written on standard error. The first failed write to `log_file` writes one `log.file-failed` line on standard error and the file is not tried again. Common keys `at`, `level`, `event`, `board`, `card`, `run`, `message`; events and their extra keys:

| Event | Level | Extra keys |
| --- | --- | --- |
| `dispatcher.started` | info | `version`, `actor`, `pid`, `settings` |
| `dispatcher.stopping` | info, error for `internal-error` | `reason` (`signal`, `token-refused`, `internal-error`), `signal` |
| `dispatcher.stopped` | info | `exit_status` |
| `usage.error`, `config.invalid` | error | `config.invalid`: `key` |
| `log.file-failed` | error | `path` |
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
| `claim.given-up` | warn | `lane`, `lane_revision` |
| `command.started` | info | `pid`, `command`, `workdir`, `run_dir` |
| `command.start-failed` | error | |
| `run.running` | info | |
| `command.stopping` | info | `reason` (`timeout`, `run-ended`, `dispatcher-stopping`, `restarted`, `lost`), `pid` |
| `command.record-failed` | warn | |
| `command.record-dropped` | warn | `reason` (`no-match`, `invalid`) |
| `command.start-cancelled` | warn | `pid` |
| `command.killed` | warn | |
| `command.group-ended` | info | `pid` |
| `output.truncated` | info | `limit` |
| `command.ended` | info | `exit_status`, `signal`, `seconds` |
| `run.ended` | info | `state`, `end_reason`, `ended_by` |
| `run.reported` | info | `state`, `reason` (`no-outcome`, `signal`, `timeout`, `start-failed`, `stopped`, `restarted`, `lost`, `internal-error`, `read-refused`) |
| `run.internal-error` | error | `error_type`, `error` |
| `report.refused` | info for `run-ended`, else warn | `status`, `reason` |
| `run.unreported` | error | |
| `card.moved` | info | `outcome`, `from`, `to` |
| `move.skipped` | info | `outcome`, `reason` (`no-target`, `card-moved`, `card-elsewhere`, `board-deleted`) |
| `move.refused` | warn | `outcome`, `to`, `status`, `reason` (the server's, or `null`) |
| `check.ok`, `check.problem` (error), `check.note` | | `subject`, `lane`, `profile`, `reason` (problem: `not-dispatcher`, `skill-missing`; note: `profile-unused`, `board-missing`) |

`message` is free text. Any `kaban_` plus 64 hexadecimal characters in a line is written `kaban_[hidden]`. In `settings`, token files are paths and every value of a profile's `env` is `"***"`.

**Notes** (all start with `kaban-dispatcher: `):

| Cause | Note |
| --- | --- |
| exit without outcome | `kaban-dispatcher: the command ended with exit status <n> without reporting an outcome.` |
| signal | `kaban-dispatcher: the command was ended by signal <NAME> without reporting an outcome.` |
| time limit | `kaban-dispatcher: the command ran past its time limit of <t> seconds and was stopped.` |
| start failed | `kaban-dispatcher: the command could not be started (<short reason>).` |
| stop | `kaban-dispatcher: the dispatcher stopped while the command was running.` |
| restart | `kaban-dispatcher: the dispatcher restarted; this run's command is no longer watched.` |
| lost | `kaban-dispatcher: the dispatcher lost track of this run.` |
| internal error | `kaban-dispatcher: the dispatcher had an internal error while handling this run.` |
| refused read | `kaban-dispatcher: the server refused a read this run needed (status <n>).` |

The `<short reason>` is the operating system's error text, at most 200 code points, with the token filter applied.

**Identity check:** `GET /api/v1/whoami`, with the token when one is configured. 401: exit 5. `{"identity": false}`: passes (a configured token is then simply unused). `{"identity": true, "actor": a}` with `a` not the configured `actor`: `config.invalid` with `key` `actor`, naming both names, exit 3. Any other answer (a 503 while the server's tokens file is unusable included) is passing trouble, retried within `start_timeout`, then exit 4. A 401 here ends the start with `token.refused` and exit 5 without a `dispatcher.stopping` line, since nothing has started yet. `--check` makes the same request, so it sends no write at all.

A rewrite may change freely: `message` texts, the order of keys in a line, the module layout, how concurrency is done, and how output capping is done, as long as the stated bounds hold.

**Alternatives considered:**

- *logfmt (`key=value`) log lines.* Rejected: quoting rules differ between tools, and nested `settings` and `command` lists have no good form.
- *Tokens in environment variables of the dispatcher.* Rejected by the orchestrator's decision 11: files only.
- *A state file of claimed runs.* Rejected: the server's runs, filtered by `claimed_by`, already say which runs are the dispatcher's, and a local file could disagree with them after a crash.

### 2. Structure of the program

One `uv` project at the repository root, package `kaban_dispatcher` under `src/`:

| Module | Job |
| --- | --- |
| `__main__.py`, `cli.py` | arguments, help, version, exit statuses, signal set-up, top-level error handler |
| `config.py` | TOML load, strict validation with key paths, `Settings` frozen dataclasses, `settings_json` for the started line |
| `tokens.py` | reading token files; `hide_tokens(text)` |
| `log.py` | `Log`: one JSON line per call, to standard error and `log_file`, flushed per line, through `hide_tokens` |
| `api.py` | `KabanApi`: one method per request; errors `Transient`, `Refused(status, body)`, `TokenRefused` |
| `stream.py` | the event stream reader (decision 4) |
| `model.py` | small parsed views of board, workflow, lane, card and run JSON: only the keys the dispatcher reads |
| `dispatch.py` | `Dispatcher`: event handling, sweeps, candidate rules, slots, held runs, catch-up and lost runs |
| `held_run.py` | the life of one held run (decision 6) |
| `outcomes.py` | the outcome move (decision 8) |
| `adapters/base.py` | `Adapter` and `Handle` protocols |
| `adapters/command.py` | `CommandAdapter`: placeholders, environment, run folder, process start |
| `process.py` | process group start, signals, output capture, exit info |
| `rundir.py` | the run folder and its files |
| `check.py` | `--check` |
| `backoff.py` | the retry delays |

`dispatch.py` imports no adapter module, only `adapters/base.py`; `cli.py` wires `CommandAdapter` in. The domain modules (`config.py`, `model.py`, `backoff.py`, `tokens.py`) import nothing from the others' I/O.

**The adapter boundary:**

```python
class Adapter(Protocol):
    def check(self, profile: Profile) -> list[ConfigError]: ...       # at start-up
    async def start(self, ctx: RunContext) -> Handle: ...             # raises StartFailed

class Handle(Protocol):
    pid: int
    async def wait(self) -> ExitInfo: ...                             # exit_status or signal, seconds
    async def terminate(self) -> None: ...                            # polite signal to the whole group
    async def kill(self) -> None: ...                                 # forced end of the whole group
    def alive(self) -> bool: ...                                      # any process of the group left
```

`RunContext` carries the board, card, run, lane, profile, the skill text, the card JSON, the run JSON, the run folder, the server address and the reporter's token. A later adapter (a container, a remote machine) implements the same two protocols; the dispatcher's time limit, grace periods and outcome handling stay where they are. A later change adds an `adapter` key to profiles with the default `command`; no such key exists now, because unknown keys are refused.

### 3. Concurrency

One `asyncio` event loop in one process:

- **HTTP requests** use the standard library's blocking client, each in a worker thread (`asyncio.to_thread`), with the socket time limit set to `request_timeout` and an overall `asyncio.wait_for` of `request_timeout` on the whole answer. A request that times out leaves its thread to finish on its own; its result is dropped.
- **The stream** runs in one dedicated thread (decision 4) that puts parsed messages into an `asyncio.Queue` with `loop.call_soon_threadsafe`.
- **Commands** are `asyncio` subprocesses; each held run is one `asyncio.Task`.
- **Dispatch decisions** (sweeps, event handling, claims, slot counting) run on the loop only, so the sets in decision 5 need no locks. Sweeps are serialised: a sweep asked for while one runs is merged into one more sweep after it (with the union of their boards).

Rejected: an `asyncio` HTTP client written by hand on `asyncio.open_connection` (gives clean cancellation, but means writing chunked decoding and TLS handling for the stream); a third-party async client (a dependency, decision 9); threads for everything (shared state needs locks, and process waiting is cleaner on the loop).

### 4. The stream

- One `GET /api/v1/events/stream` without filter and without `Authorization`.
- The socket time limit of that connection is `stream_silence`. Any bytes (an event, a ping, a comment) reset it, so a read that times out means silence: `stream.lost` with `reason` `silent`. A clean end is `closed`; anything else is `error`.
- The parser is a minimal server-sent events reader: `event:`, `data:` (joined with line feeds), `id:`, comment lines ignored, a blank line ends a message. Messages of type `stream.ping`, `card.commented` and unknown types are dropped silently, with no log line, after resetting the silence clock; `card.moved`, `card.updated`, `workflow.replaced`, `run.changed` and `board.deleted` go to the dispatcher.
- The stream is never filtered, so the end of a board-filtered stream after `board.deleted` never happens here: the unfiltered stream stays open across deletes, and nothing more is needed.
- On loss, the thread ends; the loop waits the retry delay, starts a new thread, and on `stream.connected` asks for a sweep with `trigger` `reconnect` (the first connection asks for `start`).
- There is no `Last-Event-ID` replay, because the server has none; the sweep covers the gap.

### 5. At most one attempt per card and lane visit

**The rule is the server's.** A card has at most one run per `lane_revision`, and a claim for a card that has one is refused with 409 `run-exists`, carrying that run. The card list's `run` is that run, or `null`. So a sweep's candidates are the cards in served lanes whose `run` is `null`, read from one card list per board, with no request per card.

**On the dispatcher's side, as defence,** three in-memory sets:

- `attempted` `(board, card, lane_revision)`: added before a claim is sent, never removed. A key in it is not claimed again in this process, except for the one retry after a claim without an answer, for claims given up (below) and for claims refused as `blocked` (the dispatcher's view of dependencies may lag the server's).
- `given_up` `(board, card, lane_revision)`: a claim whose attempt and retry both met passing trouble. Such a key may be claimed again at a later sweep (one attempt and one retry per sweep), and the lost-run rule skips its run.
- `claiming` `(board, card)`: while a claim request is in flight. The lost-run rule skips such cards, so a run whose claim answer has not arrived yet is not reported as lost.
- `held` `(board, card, run)`: runs this process holds, from the claim's 201 (or adoption) until its outcome is handled.

**Which cards a sweep or an event considers.** For a served board (workflow read and the actor listed under `actors.dispatcher`), each card in a served lane, in card number order:

1. `run` is held here: nothing (the held run's task watches it).
2. `run` has `claimed_by` the actor, is ended and not held: catch-up (decision 8).
3. `run` has `claimed_by` the actor, is open and not held: lost run (below).
4. `run` is not `null`: `has-run`.
5. Any `depends_on` card's lane is not of kind `done`: `blocked`.
6. The lane's skill cannot be read: `skill-missing`.
7. No slot: `no-slot`.
8. Stopping: nothing.
9. Else claim.

An event (`card.moved` into a served lane, `card.updated` with `depends_on`) reads that one card and applies the same steps.

`card.skipped` and `claim.refused` lines are kept in a set `(board, card, lane_revision, reason)` so each is written once.

**A claim without an answer** (passing trouble) is sent once more after `retry_initial`. A 409 `run-exists`, to any attempt, whose `run` has `claimed_by` the actor, `state` `claimed` and `started` `null` is adopted: the run is then read with `GET .../runs/<run>` for `run.json`, and the held run starts as after a 201. A second claim meeting passing trouble is given up for that sweep: one `claim.given-up` line per visit, the key goes to `given_up`, and a later sweep claims again; if the server did record a claim, that later claim's `run-exists` adopts it (the lost-run rule does not report a run whose key is in `given_up`).

**Lost runs.** At every sweep, for every board the server lists (served or not), the card list is read; each card whose `run` is open, has `claimed_by` the actor, is not in `held` and is not in `claiming`, has that run reported `failed` (`restarted` during the start-up sweep, `lost` later), which then goes through the outcome move like any other. Skipped: runs in `given_up` (see above) and runs whose report was refused with 403 or 404 (decision 10). At any sweep, a run about to be reported this way first has its leftover command ended when its process record matches (decision 7). An open run is always the current visit's, because a move out of the lane ends it, so the card lists show every open run.

### 6. The life of a held run

One task per held run:

1. **Prepare:** read the card with its body (`GET .../cards/<id>`, retried on passing trouble), and write the run folder (`run.json` from the claim's answer, `card.json` from that read, `skill.md` from the skill read before the claim).
2. **Start** through the adapter. `StartFailed`: report `failed` (`start-failed`), go to 6.
3. **Mark running:** report `running`, retried on passing trouble in the background; a 409 `run-ended` sets the run-ended flag.
4. **Watch** for the first of: the command's exit; the time limit (`timeout` from the moment the dispatcher started the process); the run-ended flag (set by a `run.changed` event for this run with an ended state, by a sweep whose card list shows this run ended or the card's `run` no longer this one, or by step 3); the stop flag.
   - time limit: `command.stopping` `timeout`, then end the command (decision 7);
   - run ended: wait up to `exit_grace` for the exit, then `command.stopping` `run-ended` and end the command;
   - stop: `command.stopping` `dispatcher-stopping`, end the command.
5. **Read the run** (retried on passing trouble). If it is still open, report `failed` with the note for the cause (exit status, signal, time limit, stop). A 409 `run-ended` means someone ended it meanwhile: read it again.
6. **Outcome move** (decision 8), then add the run to `caught_up` (so a later sweep logs `has-run` for its card and makes no second move), remove it from `held`, free the slot, and ask for a sweep with `trigger` `slot-free`.

An unexpected exception anywhere in a held run's task is caught in that task: one `run.internal-error` line (`error_type`, `error`), the command, if started, ended as on a stop, the run reported `failed` with the internal-error note (and its `failed` move), and the slot freed. The program carries on.

### 7. Processes

- Started with `asyncio.create_subprocess_exec(*argv, cwd=..., env=..., stdin=DEVNULL, stdout=PIPE, stderr=STDOUT, start_new_session=True)`. A new session makes the command the leader of a new process group whose id is its pid. No shell is ever involved.
- The program is looked up with the command's own `PATH` at start-up (configuration error when missing) and again by the operating system at each start (`StartFailed` when it has gone).
- **Ending:** `os.killpg(pgid, SIGTERM)`; poll `os.killpg(pgid, 0)` every 50 ms for `kill_grace` seconds; if the group still exists, `os.killpg(pgid, SIGKILL)` and `command.killed`. The command's own exit is still awaited, so no zombie is left. Grandchildren that start their own session leave the group and are not reached; this is stated in the README.
- **Leftovers:** when the command's first process exits and `os.killpg(pgid, 0)` still finds its group, the group is ended the same way and one `command.group-ended` line is logged; the outcome is handled once the group is gone.
- **Environment:** built from the short list of decision 1, never from a copy of the whole environment, so a secret in the dispatcher's environment does not reach the command unless a profile names it in `inherit_env`.
- **Output:** one reader task copies the pipe to `output.log` in chunks of 64 KiB, counting bytes; once at the limit it writes the truncation line once and keeps reading and dropping, so the command never blocks on a full pipe. The reader ends at end of file, which comes when every process holding the pipe has exited.
- **Exit info:** a negative return code is a signal, named with `signal.Signals(n).name`.
- **A dispatcher crash** (killed with `SIGKILL`) leaves its commands running, since they are in their own sessions. After a restart, any sweep that is about to report one of its own open runs it does not hold (`restarted` or `lost`; the start-up sweep may have failed) first reads its process record; when a process with that `pgid` is alive with a start time equal to `start_time`, the group is ended (`command.stopping` `restarted` or `lost`, `SIGTERM`, `kill_grace`, `SIGKILL`) before the run is reported `failed`. When no process has that id but the group `pgid` still has members (the leader exited while no dispatcher watched), the group is ended only if a member started within `max_seconds` of `start_time` (see the run-folder section of decision 1); records of runs that are no longer open are cleared at start in the same way. The start time, to the finest unit the system gives, is what answers a reused process id: an unrelated process that got the same id has another start time and is left alone, as is a run with no record. The lock on `state_dir` (decision 1) keeps a second dispatcher from doing this to a live one's commands.

### 8. Outcomes and moves

For a run that has ended:

1. `end_reason` `card-moved`: `move.skipped` `card-moved`. This includes a card left in its lane because the move that ended its run failed to write the card.
2. Read the workflow. Target is `outcomes[run.lane][run.state]`. None: `move.skipped` `no-target`.
3. `POST .../move` with `{"lane": target, "actor": actor, "lane_revision": run.lane_revision}`, once. 200: `card.moved`. 409 whose body holds `card` (the server's answer for a stale `lane_revision`; also `reason` `lane-revision`, should the server add one): the card has left that visit, `move.skipped` `card-elsewhere`. Any other 409 (no transition matches, `file-changed`) and any other refusal: `move.refused` at `warn` with `status`, `reason` or `null`, and the server's `error` in `message`; the card is left where it is. Passing trouble: retried with the delays.

A lane that a replaced workflow made into another kind names no outcomes, so its run's outcome gets `move.skipped` `no-target`; the held run is otherwise watched and reported as usual.

No card read and no `revision` are needed: the `lane_revision` condition is exactly "only if the card is still on this visit", and edits or comments in between do not matter.

**Catch-up:** a sweep that finds, in a served lane, a card whose `run` has `claimed_by` the actor, an ended `state`, is not held and is not yet in the `caught_up` set, adds it there, reads the run (`GET .../runs/<run>`, since the card's summary has no `end_reason`) and runs steps 1 to 3 with the run's `lane` and the card's `lane_revision`. A run ended `card-moved` can be found here, when the move's card write failed and the card stayed. A run reported `failed` by the lost-run rule goes the same way at once. A card whose run is in `caught_up` gets one `card.skipped` `has-run` line.

### 8a. Deleted boards

- **`board.deleted` for a served board:** remove its workflow cache and its `not-dispatcher` marks, take it out of every pending sweep, log `board.dropped` once, and mark the absence as begun by a drop (so the next sweeps that find a named board missing write no `board.skipped`). The stream and the program carry on. For a board it does not serve, the event is ignored.
- **Held runs on it:** the server refuses a delete while any run is `claimed` or `running`, so a held run on a deleted board has already ended; its task is only waiting for its command to exit or about to move the card. The task gets a `board-gone` flag: the command is still ended as usual (exit grace, then signals), so nothing is left running; no report, no read and no move is sent; the outcome is logged `move.skipped` `board-deleted`; the run folder stays; the slot is freed when the command has ended. A catch-up not yet made is dropped with the board's state.
- **A 404 under a board** (the delete raced a read, a claim or a move): a sweep's board read ends that board's part of the sweep with `board.skipped` `board-missing`; a claim's or move's 404 is `claim.refused` or `move.refused` with `status` 404, written once and never retried, like any other 4xx.
- **The same key again:** the next `card.moved` event on that board, or the next sweep, reads its workflow afresh, exactly as for a board never seen. Card ids are never reused across boards, so no per-card set can match a card of the new board; the once-only log sets are kept as they are.
- **A named board missing** (at start or after a delete) is noted once per absence and served when it appears; it is never a reason to exit.

### 9. Dependencies

No runtime dependency beyond the standard library:

- TOML: `tomllib`. Rejected: a third-party TOML library (needed only for writing TOML, which the dispatcher never does).
- HTTP and TLS: `urllib.request` and `http.client` in worker threads. Rejected: `httpx` or `aiohttp` (a dependency for what a few dozen lines do; the Kaban client has none either).
- Server-sent events: the reader of decision 4. Rejected: an SSE client library (the format is a few lines of parsing).
- Configuration validation: hand-written, so every error carries the key path. Rejected: a schema library (its messages and paths would become part of the contract).
- Processes and signals: `asyncio` subprocesses, `os.killpg`. Rejected: `psutil` (would find children outside the group, but adds a compiled dependency; the group is enough for this change).

Development only, as in the Kaban server and client: `ruff`, `mypy`, `pytest`, at the same pinned ranges, with `exclude-newer` set as there. No `pytest-asyncio`: tests that need the loop call `asyncio.run` themselves. Rejected: `pytest-asyncio` (one more plugin for a few tests).

### 10. Retry delays

`Backoff(initial, maximum)`: `initial`, then double, at most `maximum`; `reset()` after a success. One `Backoff` per thing retried (the stream; each held run's report or read; each outcome move), so one failing request never slows another. Retried: the stream, `running` and `failed` reports, the card read after a claim, the read of a run after its command ended, and an outcome move's workflow read and move. Not retried: claims (one retry after no answer per sweep, decision 5), sweeps (the next trigger runs a new one), and every 4xx answer to a claim, report or move other than 401.

**Passing trouble** is: no connection, no answer within `request_timeout`, a 5xx, 408, 429, or an answer that is not JSON.

**Reads:** a 404 keeps its meanings (decision 8a). A refused read of a run during catch-up is retried at each sweep but logged once per run. Any other refusal of a read (not 401; for example 400, 403, 409) is one `request.failed` line and is not retried within that step: a sweep goes on with the next card or board and the next sweep starts afresh; a held run whose step needed the read is ended as for an internal error, with the refused-read note (`run.reported` `read-refused`). At start-up the identity check keeps its own rule (any answer but 200 or 401 counts as not reaching the server).

**A refused report** (403 or 404) gets one `report.refused` line at `warn`, is not sent again, and its run is put in a set the lost-run rule skips, so it is never reported again in this life; the card stays. It does not change the exit status of a later clean stop: `run.unreported` and status 1 are only for a run left unreported at the stop deadline.

A 401 on any request sets the stop flag with `reason` `token-refused` and the final status 5.

### 11. Start, stop and check

- **Start:** decisions in the order of the `dispatcher-command` spec. `state_dir` is created after the configuration is valid, then the lock is taken, then the started line.
- **Stop:** `SIGTERM` and `SIGINT` handlers set the stop flag (`loop.add_signal_handler`). The stop deadline is `stop_timeout` from the first signal; held runs end their commands, report and move as in decision 6; a task still not done at the deadline is cancelled and logged `run.unreported`. A second signal calls `kill()` on every handle at once.
- **`--check`:** the configuration, one `GET /api/v1/boards` (exit 4 on failure), `GET /api/v1/whoami` (exit 5 on 401, 3 for another actor), then for each served board its workflow: a `check.note` `board-missing` for a named board the server does not list (not a problem: it is served once it exists), `not-dispatcher` for a board with a served lane where the actor is not listed, `skill-missing` for each served lane whose skill cannot be read, `profile-unused` for a profile no served lane names. It sends no `POST`, takes no lock and creates no folder; its only write on disk is appending to `log_file` when set (creating the file).

### 12. Internal errors

Two levels. An unexpected exception inside a held run's task is contained there (decision 6): `run.internal-error`, the command ended, the run reported `failed` with the internal-error note; the program carries on. Any other unexpected exception reaches the top-level handler, which logs `dispatcher.stopping` with `reason` `internal-error` at `error`, runs the stop sequence, and exits 1. Both write only JSON lines: no traceback or other text reaches standard error or `log_file`. A crash that leaves commands running unreported is thereby limited to the process being killed from outside, which decision 7 covers at the next start. Neither has a scenario a checker can produce from outside.

### 13. The builder's own tests

Tests live in `tests/` and never use the external checks:

- **Unit tests:** configuration validation (one test per key rule, key paths), placeholders, environment building, `hide_tokens`, `Backoff`, the SSE parser, the candidate rules of decision 5 on parsed JSON.
- **A stand-in Kaban server** (`tests/fake_kaban.py`): a threaded HTTP server holding boards, workflows, cards and runs in memory, implementing the requests of the Context section with the claim refusals, 401 for a configured token, the stream with pings, and switches to drop, delay or fail chosen requests. It is the builder's own model of the API, not the server.
- **Stand-in commands** (`tests/standins/`): small scripts that record their arguments, environment, working directory, process group and signals to a file, and then report, exit, sleep, ignore `SIGTERM`, spawn a child or flood output.
- **Program tests:** `kaban-dispatcher` started as a subprocess against the stand-in server with short timings.
- **An optional end-to-end test** starts a real Kaban server from a sibling checkout when the setting `KABAN_SERVER_CMD` names its start command, and is skipped otherwise.

### 14. Quality gates

From the repository root, all exiting 0:

```
uv run ruff format --check .
uv run ruff check .
uv run mypy
uv run pytest
```

`pyproject.toml` sets `requires-python = ">=3.14,<3.15"`, the script `kaban-dispatcher = "kaban_dispatcher.__main__:main"`, ruff with `line-length = 88` and the rule sets `E F W I B UP SIM`, mypy `strict = true` over `src` and `tests`, and pytest's `testpaths = ["tests"]`, as in the Kaban client.

### 15. Deliberately simple in this change

The builder must not build these:

- no retry of a failed run, no priorities, no scheduling beyond oldest first;
- no budget enforcement (`KABAN_BUDGET_USD` is only passed on);
- no cost reported by the dispatcher;
- no configuration reload, no `SIGHUP` handling;
- no persistence of its own beyond the run folders and the log;
- no cleanup or rotation of run folders, output files or the log file;
- no second adapter, no `adapter` key;
- no comments or card edits by the dispatcher;
- no handling of `waiting` lanes;
- no service files (launch agent, systemd unit).

### 16. Example profile for a real harness (untested)

The README shows one profile for a coding agent run headless, marked untested and not exercised by any test:

```toml
[profiles.planner]
command = ["coding-agent", "--headless", "--prompt-file", "{skill_file}", "--add-dir", "{run_dir}"]
workdir = "../checkouts/project"
timeout = 5400
reporter = "agent:planner"
reporter_token_file = "planner.token"
env = { AGENT_MODEL = "a-model-name" }
```

with a skill file that tells the agent to read the card with `kaban card show "$KABAN_CARD" --json`, write results as comments, and finish with `kaban run report "$KABAN_CARD" "$KABAN_RUN" done --note ...`. The program and option names are placeholders for whichever harness the owner sets up.

### 17. The same-user limit

The command runs as the user who runs the dispatcher. It can read whatever that user can: the configuration, the dispatcher's own token file and every profile's reporter token file. The reporter token therefore is not a security boundary: it keeps an honest agent's reports apart from the dispatcher's, not a hostile agent from the dispatcher's identity. This change narrows what leaks by accident and stops there:

- the configuration and token files, checked as opened, must be regular files not readable or writable by group or others (refused at start; a folder or other kind of file gets the same message);
- the process records live under `state_dir`, outside any folder a command works in;
- the command gets a minimal environment, so secrets in the dispatcher's environment do not reach it unless named in `inherit_env`;
- the `settings` of the started line hold no token and no `env` value.

The README says so in plain words, and that an agent that is not trusted must run in a sandbox or as another user, which this version does not provide (a later adapter). Rejected: running each command as another user (needs privileges and set-up outside this change); filtering the run folder or the output file (fragile, and the files the command could read are the issue, not those it writes).

## Risks / Trade-offs

1. [Two dispatchers sharing one actor name would report each other's runs `failed` as lost] → each dispatcher needs its own actor (proposal, assumption 34), stated in the README and the configuration's comment. A run carries only `claimed_by`, so nothing on the server can tell them apart.
2. [A dispatcher killed from outside leaves its commands running until it is started again] → the next start ends each command whose process group id and start time match its record, then reports its run `failed` (decision 7). Without a next start, or for a grandchild in its own session, the owner may still have to end a process by hand.
3. [Grandchildren that start their own session escape `killpg`] → stated in the README; a container adapter later can contain them.
4. [A server without `GET /api/v1/whoami` (the amended `add-runs` not deployed)] → the start ends with status 4 and a `request.failed` line naming that path, so the mismatch is visible at once.
5. [Blocked is computed here as well as on the server] → the server's `blocked` refusal still guards; a disagreement only costs one refused claim and a `claim.refused` line.
6. [Each sweep reads one card list per board on the server, served or not, for the lost-run rule] → one request per board per interval; acceptable for one owner's boards.
7. [Stale threads after a request time-out] → each holds one socket until the server answers or the socket time limit ends it; bounded by `request_timeout`.
8. [The output file may hold a token the command printed] → it stays in a folder only the user can read and is never copied anywhere (assumption 38).
9. [Without `stream.ping` on the server] (if that change were not built) → a quiet stream is taken as dead every `stream_silence` seconds and reconnected, followed by a sweep: noisy but correct.
10. [A configuration with many boards and `boards` left out] → each sweep reads every board's workflow and card list; acceptable for one owner's boards.

## Migration Plan

- **Nothing to migrate:** a new program. Existing boards are untouched until the owner sets them up.
- **To use it on a board:**
  1. Replace the board's workflow so the `agent` lanes name a `skill` and a `runner`, `actors.dispatcher` lists the dispatcher's actor, and `outcomes` name the lanes for `done`, `needs-input` and `failed`.
  2. With identity on, create a token for the dispatcher's actor and one per reporter actor (`kaban-server token add ...`), and save each in a file named in the configuration.
  3. Write the configuration and the skill files, run `kaban-dispatcher --check`, then run it in a terminal.
- **To stop using it:** stop it with `SIGTERM` or Ctrl-C. Its runs end `failed` with the "stopped" note and the cards go where `outcomes.failed` names.
- **Rollback:** nothing on the server depends on the dispatcher; removing it leaves at most runs reported `failed`.
