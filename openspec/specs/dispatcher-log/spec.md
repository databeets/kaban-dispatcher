# dispatcher-log Specification

## Purpose

Gives the dispatcher a record that a person and a program can both read: one JSON object per line for each thing it did or decided not to do, with fixed event names and keys, the board, card and run it concerns, and never a token. The server, board `build`, workflow `W`, `F`, `C`, `S`, the relay, the log and "card `<id>` in `work`" are as defined in the `run-dispatch` spec.

## Requirements

### Requirement: Log lines
Every line the dispatcher writes on standard error SHALL be one JSON object followed by a line feed, holding at least the keys `at` (UTC, `YYYY-MM-DDTHH:MM:SS.mmmZ`), `level` (`info`, `warn` or `error`), `event`, `board`, `card` and `run` (strings, or `null` where they do not apply) and `message` (a non-empty text for people, not part of the contract).

#### Scenario: Every line is an object with the common keys
- **GIVEN** the dispatcher is running and `S` reports `done`
- **WHEN** card `<id>` is moved to `work`, 3 seconds pass, and the dispatcher is signalled
- **THEN** every line of standard error parses as a JSON object with the keys `at`, `level`, `event`, `board`, `card`, `run` and `message`, `at` matching `^[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}\.[0-9]{3}Z$`, and the lines are in the order of their `at`

### Requirement: The log is ASCII
Every character of a log line outside printable ASCII (U+0020 to U+007E) SHALL be written as a JSON `\u` escape, a character beyond U+FFFF as its two escaped surrogate halves. Standard error and `log_file` SHALL receive nothing but such lines, an internal error included.

#### Scenario: Line and direction characters from the board are escaped
- **GIVEN** the workflow of `build` is `W` in which the lane `work` has the skill made of the letters `do`, then U+202E (RIGHT-TO-LEFT OVERRIDE), then U+00E9, then `x`, and the dispatcher is running
- **WHEN** card `<id>` is moved to `work` and 3 seconds pass, and the dispatcher is signalled
- **THEN** every byte of every log line is a line feed or between 0x20 and 0x7E, and the log has a `card.skipped` line for `<id>` with `reason` `"skill-missing"` whose `skill`, once parsed, holds U+202E and U+00E9

### Requirement: The log file
When `log_file` is set, the dispatcher SHALL also append every line, as written on standard error, to that file, creating it with mode 0600 if missing and keeping what it already holds.

#### Scenario: Lines are appended
- **GIVEN** `C` with `log_file = "dispatcher.log"`, and `F/dispatcher.log` holds one line `{"earlier": true}`
- **WHEN** the dispatcher is started and signalled 3 seconds later
- **THEN** `F/dispatcher.log` starts with that line, and the lines after it equal the lines of standard error

### Requirement: A log file that cannot be written
When writing to `log_file` first fails, the dispatcher SHALL write one `log.file-failed` line at `error`, naming the file in its `path` and `message`, on standard error, once in its life, and SHALL keep running and logging on standard error.

#### Scenario: The log file is a folder
- **GIVEN** `C` with `log_file = "dispatcher.log"`, and `F/dispatcher.log` is a folder
- **WHEN** the dispatcher is started and card `<id>` is moved to `work`
- **THEN** within 3 seconds the card has a run claimed by `dispatcher`, the dispatcher is still running, and standard error has exactly one `log.file-failed` line, whose `message` contains the path of `F/dispatcher.log`, followed by further log lines

### Requirement: Lifecycle events
The log SHALL have `dispatcher.started` (`version`, `actor`, `pid`, `settings`) once per start after the configuration is valid, `dispatcher.stopping` (`reason`: `signal`, `token-refused` or `internal-error`; `signal`) when a stop begins, and `dispatcher.stopped` (`exit_status`) as the last line after any `dispatcher.started`; `usage.error`, `config.invalid` (`key`) and `log.file-failed` (`path`) at level `error`.

#### Scenario: Start and stop
- **GIVEN** the server is running
- **WHEN** the dispatcher is started and signalled 3 seconds later
- **THEN** the first line has `event` `"dispatcher.started"`, a line has `event` `"dispatcher.stopping"`, `reason` `"signal"` and `signal` `"SIGTERM"`, and the last line has `event` `"dispatcher.stopped"` and `exit_status` 0

#### Scenario: Configuration error line
- **GIVEN** `C` with `max_runs = 0`
- **WHEN** the dispatcher is started
- **THEN** standard error is exactly one line, with `level` `"error"`, `event` `"config.invalid"` and `key` `"max_runs"`

### Requirement: Connection events
The log SHALL have `server.reachable` when the server first answers and after it answers again, `request.failed` (`method`, `path`, `status`, `retry_in`) at `warn`, `token.refused` (`method`, `path`) at `error`, `stream.connected`, `stream.lost` (`reason`) at `warn`, `sweep.started` (`trigger`), `sweep.finished` (`claimed`) and `sweep.failed` at `warn`.

#### Scenario: Sweep lines
- **GIVEN** the server is running and card `<id>` is in `work`
- **WHEN** the dispatcher is started and 3 seconds pass
- **THEN** the log has a `sweep.started` line with `trigger` `"start"` followed by a `sweep.finished` line with `claimed` 1

#### Scenario: Interval sweeps are named
- **GIVEN** the dispatcher is running
- **WHEN** 5 seconds pass
- **THEN** the log has at least one `sweep.started` line with `trigger` `"interval"`

### Requirement: Dispatch events
The log SHALL have `board.dropped`, `board.skipped` (`reason`: `not-dispatcher`, `board-missing`), `card.skipped` (`lane`, `lane_revision`, `runner`, `skill`, `reason`: `has-run`, `blocked`, `no-slot`, `skill-missing`), `run.claimed` (`lane`, `lane_revision`, `runner`, `skill`, `reporter`, `adopted`), `claim.refused` (`lane`, `lane_revision`, `status`, `reason`) and `claim.given-up` (`lane`, `lane_revision`), at `info`; `board.skipped`, `claim.given-up` and a non-409 `claim.refused` at `warn`.

#### Scenario: A claim line
- **GIVEN** the dispatcher is running
- **WHEN** card `<id>` is moved to `work`
- **THEN** the log has a `run.claimed` line with `board` `"build"`, `card` `"<id>"`, `run` `"r1"`, `lane` `"work"`, `lane_revision` 2, `runner` `"stand-in"`, `skill` `"do-work"`, `reporter` `"agent:stand-in"` and `adopted` `false`

### Requirement: Command events
The log SHALL have `command.started` (`pid`, `command`, `workdir`, `run_dir`), `command.start-failed` at `error`, `run.running`, `command.stopping` (`reason`: `timeout`, `run-ended`, `dispatcher-stopping`, `restarted` or `lost`; `pid`), `command.killed`, `command.record-failed`, `command.record-dropped` (`reason`) and `command.start-cancelled` at `warn`, `command.group-ended` (`pid`), `output.truncated` (`limit`) and `command.ended` (`exit_status`, `signal`, `seconds`).

#### Scenario: Command lines
- **GIVEN** the dispatcher is running and `S` exits 3
- **WHEN** card `<id>` is moved to `work` and 3 seconds pass
- **THEN** the log has, for run `r1`, a `command.started` line whose `pid` is `S`'s process id and whose `command` is the list of arguments `S` received with its program first, and a `command.ended` line with `exit_status` 3 and `signal` `null`

### Requirement: Outcome events
The log SHALL have `run.ended` (`state`, `end_reason`, `ended_by`) when a run it holds or catches up has ended, `card.moved` (`outcome`, `from`, `to`), `move.skipped` (`outcome`, `reason`: `no-target`, `card-moved`, `card-elsewhere` or `board-deleted`) and `move.refused` (`outcome`, `to`, `status`, `reason`) at `warn`.

#### Scenario: Outcome lines
- **GIVEN** the dispatcher is running and `S` reports `done`
- **WHEN** card `<id>` is moved to `work` and 3 seconds pass
- **THEN** the log has, for run `r1`, a `run.ended` line with `state` `"done"`, `end_reason` `"reported"` and `ended_by` `"agent:stand-in"`, and then a `card.moved` line with `outcome` `"done"` and `to` `"review"`

### Requirement: Report events
The log SHALL have `run.reported` (`state`, `reason`) for each report the dispatcher makes, `report.refused` (`status`, `reason`) at `info` when `reason` is `run-ended` and at `warn` otherwise, and `run.internal-error` (`error_type`, `error`) and `run.unreported` at `error`.

#### Scenario: A failed report line
- **GIVEN** the dispatcher is running and `S` exits 3
- **WHEN** card `<id>` is moved to `work` and 3 seconds pass
- **THEN** the log has, for run `r1`, a `run.reported` line with `state` `"failed"` and `reason` `"no-outcome"`

### Requirement: Check events
In check mode the log SHALL have `check.ok` (`subject`), `check.problem` (`subject`, `lane`, `reason`: `not-dispatcher` or `skill-missing`) at `error`, and `check.note` (`subject`, `profile`, `reason`: `profile-unused` or `board-missing`).

#### Scenario: Check lines name their subject
- **GIVEN** the server is running with board `build`
- **WHEN** the checker runs `kaban-dispatcher --config C --check`
- **THEN** every line other than `dispatcher.started` and `dispatcher.stopped` has an `event` that starts with `check.` or is `server.reachable`, and the `check.ok` line for board `build` has `subject` `"board"`

### Requirement: Once per decision
A `card.skipped` or `claim.refused` line SHALL be written at most once per board, card, lane revision and reason in one life of the program, a `board.skipped` line with `not-dispatcher` at most once per board and version of its workflow, and one with `board-missing` at most once per absence of the board. A `request.failed` line for a refused read of a run during catch-up SHALL be written at most once per run.

#### Scenario: A refused catch-up read is logged once
- **GIVEN** card `<id>` is in `work` with run `r1`, claimed through the API by `dispatcher` and reported `done` by `agent:stand-in`, and the dispatcher runs through a relay that answers every `GET` of `r1` itself with 403 and `{"error": "not allowed"}`
- **WHEN** the dispatcher runs for 7 seconds, covering at least three sweeps
- **THEN** the log has exactly one `request.failed` line whose `path` names `r1`, with `status` 403, the card is still in `work`, and the dispatcher is still running

#### Scenario: Sweeps do not repeat a skip
- **GIVEN** card `<id>` in `work` has a run at its lane revision that ended `failed`, claimed by `dispatcher-2`
- **WHEN** the dispatcher runs for 7 seconds, covering at least three sweeps
- **THEN** the log has exactly one `card.skipped` line for `<id>`

### Requirement: No token in the log
No line the dispatcher writes, on standard error or in `log_file`, SHALL hold a token: any text `kaban_` followed by 64 hexadecimal characters, from any source, SHALL be written as `kaban_[hidden]`.

#### Scenario: Tokens never logged
- **GIVEN** the server runs with identity on, `C` names the dispatcher's token file and a `reporter_token_file` holding `<A>`, the dispatcher is started with `log_file` set, and `S` reports `done`
- **WHEN** card `<id>` is moved to `work`, 3 seconds pass, and the dispatcher is signalled
- **THEN** neither the dispatcher's token nor `<A>` appears on standard error or in the log file

#### Scenario: Token-shaped text from the board is hidden
- **GIVEN** the workflow of `build` is `W` in which the lane `work` has the skill `kaban_0123456789abcdef0123456789abcdef0123456789abcdef0123456789abcdef`, and the dispatcher is running
- **WHEN** card `<id>` is moved to `work` and 3 seconds pass
- **THEN** the log has a `card.skipped` line for `<id>` with `reason` `"skill-missing"`, no line contains `0123456789abcdef0123456789abcdef`, and some line contains `kaban_[hidden]`

### Requirement: No token in notes or files
The dispatcher SHALL NOT write a token into a run's note, a comment, a card, a run folder file it writes, or standard output.

#### Scenario: Notes and folder are clean
- **GIVEN** the server runs with identity on, `C` names the dispatcher's token file and a `reporter_token_file` holding `<A>`, the dispatcher is running, and `S` exits 3
- **WHEN** card `<id>` is moved to `work` and 3 seconds pass
- **THEN** the run's `note`, `run.json`, `card.json` and `skill.md` in its run folder, and standard output contain neither the dispatcher's token nor `<A>`
