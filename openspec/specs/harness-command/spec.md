# harness-command Specification

## Purpose

Starts the harness for a claimed run through the one adapter of this change, a command: the profile's argument list with placeholders filled in, in its own process group, with the run's details in its environment and its run folder, its output kept in a capped file, and ended by signal when it runs too long or its run has ended. The server, board `build`, workflow `W`, the folder `F`, configuration `C`, stand-in `S`, the relay and "card `<id>` in `work`" are as defined in the `run-dispatch` spec. "The run folder" is the folder named by `KABAN_RUN_DIR` in `S`'s environment.

## Requirements

### Requirement: The command is started once per claim
After each claim it makes or adopts, the dispatcher SHALL write the run folder and start the profile's command exactly once, within 2 seconds of the claim's answer. It SHALL start no command for a run it did not claim. Between the start of the command and the writing of its process record, nothing SHALL interrupt the dispatcher's handling of the run without the command being ended, with one `command.start-cancelled` line at `warn` when it is.

#### Scenario: One start for one claim
- **GIVEN** the dispatcher is running and `S` sleeps
- **WHEN** card `<id>` is moved to `work` and 5 seconds pass
- **THEN** `S` has been started exactly once, and its record shows that it started within 2 seconds of the run's `claimed` time

### Requirement: Arguments without a shell
The command SHALL be started with exactly the profile's `command` list as its arguments, the first being the program, each element filled in by the placeholders and passed as one argument, never split and never read by a shell.

#### Scenario: Arguments are passed as given
- **GIVEN** `C` with `command = ["S", "a b", "$HOME", "x;echo y", "*", ""]` and the dispatcher is running
- **WHEN** card `<id>` is moved to `work`
- **THEN** `S` records exactly the five arguments `a b`, `$HOME`, `x;echo y`, `*` and the empty string after its program name

### Requirement: Placeholders
In each element of `command`, `{board}`, `{card}`, `{run}`, `{lane}`, `{run_dir}` and `{skill_file}` SHALL be replaced by the board key, the card id, the run id, the lane slug, the run folder's absolute path and the absolute path of the run folder's `skill.md`; `{{` SHALL become `{` and `}}` SHALL become `}`.

#### Scenario: Every placeholder
- **GIVEN** `C` with `command = ["S", "{board}", "--card={card}", "{run}", "{lane}", "{run_dir}", "{skill_file}", "{{card}}"]` and the dispatcher is running
- **WHEN** card `<id>` is moved to `work`
- **THEN** `S` records the arguments `build`, `--card=<id>`, `r1`, `work`, the value of its `KABAN_RUN_DIR`, the value of its `KABAN_SKILL_FILE` and `{card}`

### Requirement: Environment of the command
The command's environment SHALL hold only: `PATH`, `HOME`, `USER`, `LOGNAME`, `SHELL`, `LANG`, every `LC_*` variable, `TMPDIR` and `TERM`, from the dispatcher's own environment where set; then each name of the profile's `inherit_env` that the dispatcher's environment sets, with its value; then the profile's `env`; then the variables of "Kaban settings for the command". Nothing else SHALL reach it.

#### Scenario: A secret of the dispatcher's does not reach the command
- **GIVEN** the dispatcher was started with `PATH` and `HOME` set, `SECRET_MARK=hidden`, `KABAN_TOKEN_FILE=/nowhere` and `KABAN_PORT=1` in its environment
- **WHEN** card `<id>` is moved to `work`
- **THEN** `S` records the same `PATH` and `HOME` as the dispatcher's, and no `SECRET_MARK`, no `KABAN_TOKEN_FILE` and no `KABAN_PORT`, and no value `hidden`

#### Scenario: A name in inherit_env is passed on
- **GIVEN** `C` with `inherit_env = ["CHECK_MARK", "NOT_SET_MARK"]` in `stand-in`, and the dispatcher was started with `CHECK_MARK=kept` and without `NOT_SET_MARK` in its environment
- **WHEN** card `<id>` is moved to `work`
- **THEN** `S` records `CHECK_MARK=kept` and no `NOT_SET_MARK` variable

#### Scenario: The exact set of names
- **GIVEN** `C` with `env = { HARNESS_MODE = "test" }` in `stand-in`, and the dispatcher was started with an environment holding exactly `PATH`, `HOME`, `LANG=C.UTF-8`, `LC_CTYPE=C.UTF-8`, `OTHER_MARK=1` and `KABAN_ACTOR=owner`, plus only what the launcher of the program (such as `uv run`) adds of names outside the list of this requirement
- **WHEN** card `<id>`, created without a budget, is moved to `work`
- **THEN** the names `S` records are exactly `PATH`, `HOME`, `LANG`, `LC_CTYPE`, `HARNESS_MODE`, `KABAN_URL`, `KABAN_BOARD`, `KABAN_CARD`, `KABAN_RUN`, `KABAN_LANE`, `KABAN_LANE_REVISION`, `KABAN_RUNNER`, `KABAN_ACTOR`, `KABAN_SKILL`, `KABAN_SKILL_FILE` and `KABAN_RUN_DIR`, apart from names the operating system itself adds to every process it starts (such as `__CF_USER_TEXT_ENCODING` on macOS: the names that also appear in a process the checker starts itself with an empty environment), and `KABAN_ACTOR` is `agent:stand-in`

### Requirement: Kaban settings for the command
The command SHALL get `KABAN_URL` (the server address without a trailing `/`), `KABAN_BOARD`, `KABAN_CARD`, `KABAN_RUN`, `KABAN_LANE`, `KABAN_LANE_REVISION`, `KABAN_RUNNER` (the profile's name), `KABAN_ACTOR` (the profile's `reporter`), `KABAN_RUN_DIR` and `KABAN_SKILL_FILE` (absolute paths).

#### Scenario: The run's settings
- **GIVEN** the dispatcher is running
- **WHEN** card `<id>` is moved to `work`
- **THEN** `S` records `KABAN_URL=http://127.0.0.1:P`, `KABAN_BOARD=build`, `KABAN_CARD=<id>`, `KABAN_RUN=r1`, `KABAN_LANE=work`, `KABAN_LANE_REVISION=2`, `KABAN_RUNNER=stand-in` and `KABAN_ACTOR=agent:stand-in`, and `KABAN_RUN_DIR` and `KABAN_SKILL_FILE` are absolute paths

#### Scenario: The agent can use the client as it is
- **GIVEN** the dispatcher is running and `S` runs `kaban card show "$KABAN_CARD" --json` and then `kaban run report "$KABAN_CARD" "$KABAN_RUN" done --note "Done."` with no settings of its own
- **WHEN** card `<id>` is moved to `work`
- **THEN** both commands exit 0, the first prints the card `<id>`, and the run `r1` has `state` `"done"`, `ended_by` `"agent:stand-in"` and `note` `"Done."`

### Requirement: The reporter's token
When the profile names `reporter_token_file`, the command SHALL get the token from it as `KABAN_TOKEN`. Without it, `KABAN_TOKEN` SHALL be unset. The token SHALL NOT be passed in an argument or a file of the run folder.

#### Scenario: Token in the environment only
- **GIVEN** identity is on, a token `<A>` was made for `agent:stand-in`, `C` names a `server.token_file` holding the dispatcher's token and `reporter_token_file` holding `<A>`, and the dispatcher is running
- **WHEN** card `<id>` is moved to `work` and `S` reports `done`
- **THEN** `S` records `KABAN_TOKEN=<A>`, no argument of `S` contains `<A>`, no file of the run folder contains `<A>`, and the run has `ended_by` `"agent:stand-in"`

#### Scenario: No token without a token file
- **GIVEN** the dispatcher is running with `C` as defined
- **WHEN** card `<id>` is moved to `work`
- **THEN** `S` records no `KABAN_TOKEN` variable

### Requirement: Skill and budget for the command
`KABAN_SKILL` SHALL be the lane's skill name, and unset when the lane has none. `KABAN_BUDGET_USD` SHALL be the card's `ai_budget_usd` as a decimal number, and unset when the card has none. The dispatcher SHALL NOT enforce the budget.

#### Scenario: Skill and budget given
- **GIVEN** the dispatcher is running, and card `<id>` was created with `"ai_budget_usd": 2.5`
- **WHEN** the card is moved to `work`
- **THEN** `S` records `KABAN_SKILL=do-work` and `KABAN_BUDGET_USD=2.5`

#### Scenario: Neither given
- **GIVEN** the workflow of `build` is `W` in which the lane `work` has no skill, and the dispatcher is running
- **WHEN** card `<id>`, created without a budget, is moved to `work`
- **THEN** `S` records neither `KABAN_SKILL` nor `KABAN_BUDGET_USD`

### Requirement: The run folder
Each run SHALL get a new folder `<state_dir>/runs/<board>/<card>/<run>-<claimed>/`, `<claimed>` being the run's `claimed` time without `-` and `:` (`20261128T100000Z`). It SHALL be readable only by the dispatcher's user (mode 0700, files 0600) and SHALL be kept after the run.

#### Scenario: Where the folder is
- **GIVEN** the dispatcher is running
- **WHEN** card `<id>` is moved to `work`, `S` reports `done`, and 3 seconds pass
- **THEN** `KABAN_RUN_DIR` as `S` recorded it is `F/state/runs/build/<id>/r1-<claimed>` with `<claimed>` the run's `claimed` time so written, and that folder still exists with mode 0700

### Requirement: Files of the run folder
Before the command starts, the run folder SHALL hold `run.json` (the run as the claim answered it), `card.json` (the card with its `body`, as read after the claim) and `skill.md` (the skill file's bytes, or empty when the lane has no skill).

#### Scenario: The files the command finds
- **GIVEN** the dispatcher is running
- **WHEN** card `<id>` is moved to `work`
- **THEN** at its start `S` finds `run.json` parsing to a run with `id` `"r1"` and `state` `"claimed"`, `card.json` parsing to a card with `id` `"<id>"`, `lane` `"work"` and a `body` key, and `skill.md` holding exactly `Do the work.` and a line feed

#### Scenario: Empty skill file for a lane without a skill
- **GIVEN** the workflow of `build` is `W` in which the lane `work` has no skill, and the dispatcher is running
- **WHEN** card `<id>` is moved to `work`
- **THEN** the file named by `S`'s `KABAN_SKILL_FILE` exists and is empty

### Requirement: Working directory and input
The command SHALL run in the profile's `workdir`, or in the run folder when the profile names none, and its standard input SHALL be empty.

#### Scenario: Default working directory
- **GIVEN** the dispatcher is running
- **WHEN** card `<id>` is moved to `work`
- **THEN** `S` records its working directory equal to its `KABAN_RUN_DIR`, and reading its standard input ends at once with no bytes

#### Scenario: Working directory from the profile
- **GIVEN** a folder `F/work-area` exists and `C` has `workdir = "work-area"` in `stand-in`, and the dispatcher is running
- **WHEN** card `<id>` is moved to `work`
- **THEN** `S` records its working directory as `F/work-area`

### Requirement: The command's own process group
The command SHALL be started as the leader of a new process group, apart from the dispatcher's.

#### Scenario: Process group
- **GIVEN** the dispatcher is running
- **WHEN** card `<id>` is moved to `work`
- **THEN** `S` records a process group id equal to its own process id, and different from the dispatcher's process group

### Requirement: The started process is recorded
When it starts the command, the dispatcher SHALL write the process record `<state_dir>/processes/<board>-<card>-<run>.json` (mode 0600), a JSON object: `board`, `card`, `run`, `pgid` (the command's process group), `start_time` (the process's start as the system reports it, to its finest unit, as decimal seconds since the Unix epoch) and `max_seconds` (`timeout` plus `kill_grace`). It SHALL remove it when the run's handling ends, and read it without following a symbolic link.

#### Scenario: The record names the command
- **GIVEN** the dispatcher is running and `S` sleeps
- **WHEN** card `<id>` is moved to `work` and 3 seconds pass
- **THEN** `F/state/processes/build-<id>-r1.json` exists with mode 0600, parsing to an object whose `pgid` equals the process group id `S` recorded `start_time` is a number within 2 seconds of `S`'s start, `max_seconds` is 21, and `board`, `card` and `run` are `"build"`, `"<id>"` and `"r1"`, and the run folder holds no such record

#### Scenario: The record is removed when the run is handled
- **GIVEN** the dispatcher is running and `S` reports `done`
- **WHEN** card `<id>` is moved to `work` and 3 seconds pass
- **THEN** the card is in `review` and `F/state/processes/build-<id>-r1.json` does not exist

### Requirement: A record that cannot be written
When the process record cannot be written, the dispatcher SHALL log one `command.record-failed` line at `warn` for the run and go on with the run as usual.

#### Scenario: The records folder cannot be made
- **GIVEN** `F/state` exists with mode 0700 and holds a regular file `processes`, and the dispatcher is running and `S` sleeps
- **WHEN** card `<id>` is moved to `work` and 3 seconds pass
- **THEN** the run is `running`, `S` has been started exactly once and received no signal, and the log has exactly one `command.record-failed` line for the run

### Requirement: Output file
The command's standard output and standard error SHALL both be written, as received, to `output.log` in the run folder, up to the profile's `output_limit` bytes. Beyond it the rest SHALL be read and dropped, and one line `[kaban-dispatcher: output truncated at <limit> bytes]` and a line feed appended, after a line feed of its own when the kept output does not end with one.

#### Scenario: Output is kept
- **GIVEN** the dispatcher is running and `S` writes `out-line` and a line feed to standard output and `err-line` and a line feed to standard error, then reports `done`
- **WHEN** card `<id>` is moved to `work` and 3 seconds pass
- **THEN** the run folder's `output.log` holds both lines

#### Scenario: Output is capped
- **GIVEN** `C` with `output_limit = 1024` in `stand-in`, the dispatcher is running, and `S` writes 100,000 bytes `x` to standard output, with no line feed, and then reports `done`
- **WHEN** card `<id>` is moved to `work` and 5 seconds pass
- **THEN** the run is `done`, `S` was not held up writing, and `output.log` is exactly 1,024 bytes `x`, a line feed, `[kaban-dispatcher: output truncated at 1024 bytes]` and a line feed

#### Scenario: Output cut after a line feed gets no extra one
- **GIVEN** `C` with `output_limit = 1024` in `stand-in`, the dispatcher is running, and `S` writes 1,023 bytes `x`, a line feed and then 5,000 bytes `y` to standard output, and then reports `done`
- **WHEN** card `<id>` is moved to `work` and 5 seconds pass
- **THEN** `output.log` is exactly 1,023 bytes `x`, a line feed, `[kaban-dispatcher: output truncated at 1024 bytes]` and a line feed

### Requirement: Output stays off the board
The command's output SHALL NOT be written onto the card, into a comment, into a run's note, or into the log.

#### Scenario: Output not on the card
- **GIVEN** the dispatcher is running and `S` writes `secret-output-marker` to standard output and exits 3
- **WHEN** card `<id>` is moved to `work` and 5 seconds pass
- **THEN** the run's `note`, the card's body and comments, and the log do not contain `secret-output-marker`

### Requirement: The run is marked running
Once the command has started, the dispatcher SHALL report `running` on the run, within 2 seconds of the start, unless the run has ended by then.

#### Scenario: Running after the start
- **GIVEN** the dispatcher is running and `S` sleeps
- **WHEN** card `<id>` is moved to `work` and 3 seconds pass
- **THEN** the run `r1` has `state` `"running"` and a `started` time, and a `run.changed` event with `state` `"running"` and `actor` `"dispatcher"` was emitted

### Requirement: A command that cannot start
When the command cannot be started, the dispatcher SHALL NOT report `running`, and SHALL report the run `failed` with a note that contains `could not be started`.

#### Scenario: Program removed after the start-up check
- **GIVEN** `C` names, in place of `S`, a copy of `S` that the checker deletes after the dispatcher has logged `dispatcher.started`
- **WHEN** card `<id>` is moved to `work` and 3 seconds pass
- **THEN** the run has `state` `"failed"`, `started` `null` and a `note` that contains `could not be started`, and the log has a `command.start-failed` line for it

### Requirement: Time limit
A command still running `timeout` seconds after the moment the dispatcher started its process SHALL be ended ("Ending a command"), and the log SHALL have a `command.stopping` line with `reason` `timeout`.

#### Scenario: A hanging command is ended
- **GIVEN** `C` with `timeout = 2` in `stand-in`, the dispatcher is running, and `S` sleeps
- **WHEN** card `<id>` is moved to `work`
- **THEN** `S` receives `SIGTERM` between 2 and 3.5 seconds after its start, and after it has ended the run has `state` `"failed"` with a `note` that contains `time limit`

### Requirement: Ending a command
To end a command, the dispatcher SHALL send `SIGTERM` to its process group, and, if any process of the group is left `kill_grace` seconds later, `SIGKILL` to the group. It SHALL wait for the command to end before handling its outcome.

#### Scenario: A command that ignores the polite signal
- **GIVEN** `C` with `timeout = 2` in `stand-in` and `kill_grace = 1`, the dispatcher is running, and `S` ignores `SIGTERM` and sleeps
- **WHEN** card `<id>` is moved to `work`
- **THEN** `S` records `SIGTERM` and is then killed between 0.8 and 2 seconds later, and the log has a `command.killed` line for the run

#### Scenario: Child processes end too
- **GIVEN** `C` with `timeout = 2` in `stand-in`, the dispatcher is running, and `S` starts a child process that ignores `SIGTERM` and sleeps, records the child's process id, and sleeps
- **WHEN** card `<id>` is moved to `work` and 6 seconds pass
- **THEN** neither `S` nor its child process is running, and the run has `state` `"failed"`

### Requirement: Processes left behind by the command
When the command's first process has exited and other processes of its group are left, the dispatcher SHALL end the group as "Ending a command" states, log one `command.group-ended` line for the run, and handle the outcome once the group is gone.

#### Scenario: A child left running after the command exits
- **GIVEN** the dispatcher is running, and `S` starts a child process that sleeps, records the child's process id, and exits 3
- **WHEN** card `<id>` is moved to `work` and `kill_grace` plus 3 seconds pass
- **THEN** the child process is not running, the log has exactly one `command.group-ended` line for the run, and the run has `state` `"failed"` with a `note` that contains `exit status 3`

### Requirement: A run that ends while its command runs
When a run the dispatcher holds ends while its command is still running, by a report or by a move of the card, the command SHALL be given `exit_grace` seconds to end by itself and SHALL then be ended, with a `command.stopping` line with `reason` `run-ended`.

#### Scenario: The owner ends a stuck run
- **GIVEN** the dispatcher is running and `S` sleeps, and card `<id>` was moved to `work` and its run `r1` is `running`
- **WHEN** the owner reports `failed` on `r1`
- **THEN** `S` receives `SIGTERM` between `exit_grace` and `exit_grace` plus 2 seconds after the report

#### Scenario: The card is moved away
- **GIVEN** the dispatcher is running and `S` sleeps, and card `<id>` was moved to `work` and its run `r1` is `running`
- **WHEN** the owner moves the card to `todo`
- **THEN** `S` receives `SIGTERM` within `exit_grace` plus 2 seconds of the move, and the card is still in `todo` 3 seconds after that

#### Scenario: An agent that exits after reporting is not signalled
- **GIVEN** `C` with `exit_grace = 3`, the dispatcher is running, and `S` reports `done`, waits 1 second and exits 0
- **WHEN** card `<id>` is moved to `work` and 6 seconds pass
- **THEN** `S` has received no signal, and the card is in `review`
