# dispatcher-command Specification

## Purpose

Defines how `kaban-dispatcher` is run: its options, help and version, the `--check` mode, the steps of a start, how a stop signal ends it, and what each exit status means. The server, board `build`, workflow `W`, `F`, `C`, `S`, the relay, the log and "card `<id>` in `work`" are as defined in the `run-dispatch` spec, and "a stand-in server" as in the `dispatcher-config` spec. "Signalled" means the checker sends the dispatcher's process `SIGTERM`.

## Requirements

### Requirement: Command line
The program SHALL be run as `kaban-dispatcher [--config <file>] [--check]`, or with `--help` or `--version` alone. A value SHALL follow `--config` after a space or `=`. Any other argument, a repeated option, or `--config` without a value SHALL be a usage error: exit status 2, one `usage.error` line on standard error, nothing on standard output, and no request sent.

#### Scenario: Unknown option
- **GIVEN** `C` pointed at a stand-in server on `Q`
- **WHEN** the checker runs `kaban-dispatcher --config C --once`
- **THEN** the exit status is 2, standard output is empty, standard error is one JSON line with `event` `"usage.error"`, and the stand-in server has received no request

#### Scenario: A stray argument
- **WHEN** the checker runs `kaban-dispatcher C`
- **THEN** the exit status is 2 and standard output is empty

#### Scenario: Value after an equals sign
- **WHEN** the checker runs `kaban-dispatcher --config=C`, with `F` as its working directory, and card `<id>` is moved to `work`
- **THEN** within 3 seconds the card has a run claimed by `dispatcher`

### Requirement: Help and version
`--help` SHALL print, on standard output, a usage text that names `--config`, `--check` and `--version` and the default configuration file name, and exit 0. `--version` SHALL print one line `kaban-dispatcher <version>` and exit 0. Neither SHALL read the configuration or send a request.

#### Scenario: Help
- **WHEN** the checker runs `kaban-dispatcher --help` in an empty folder
- **THEN** the exit status is 0, standard output contains `--config`, `--check`, `--version` and `kaban-dispatcher.toml`, and standard error is empty

#### Scenario: Version
- **WHEN** the checker runs `kaban-dispatcher --version`
- **THEN** the exit status is 0 and standard output is one line matching `^kaban-dispatcher [0-9]+\.[0-9]+\.[0-9]+$`

### Requirement: Order of the start
A start SHALL go in this order: the configuration (exit 3 on an error), the lock on the state directory (exit 3), one `dispatcher.started` line, reaching the server (exit 4), the identity check (exit 5, or 3 for another actor), connecting the event stream, the process records ("Records left from an earlier life"), and then the start-up sweep. Nothing SHALL be claimed before the identity check has passed.

#### Scenario: Started line first
- **GIVEN** the server is running
- **WHEN** the dispatcher is started
- **THEN** the first line of the log has `event` `"dispatcher.started"`, `actor` `"dispatcher"`, a `pid` equal to the dispatcher's process id, a `version`, and `settings`
- **AND** a `stream.connected` line comes before the first `sweep.started` line, whose `trigger` is `"start"`

### Requirement: One dispatcher per state directory
At start, after the configuration is valid, the dispatcher SHALL take an exclusive advisory lock on the file `lock` in `state_dir`, without waiting, and hold it until it exits. If another process holds it, the dispatcher SHALL exit with status 3 after one `config.invalid` line with `key` `"state_dir"` saying that another dispatcher is using that state directory, having sent no request that changes anything on the server. `--check` SHALL take no lock.

#### Scenario: A second dispatcher on the same state directory refuses
- **GIVEN** the dispatcher is running
- **WHEN** a second `kaban-dispatcher --config C` is started with `F` as its working directory, and after it has exited card `<id>` is moved to `work` and 3 seconds pass
- **THEN** the second exits with status 3 within 2 seconds, its standard error is one `config.invalid` line with `key` `"state_dir"`, the first is still running, and the card has exactly one run, claimed by `dispatcher`, and `S` has been started exactly once

#### Scenario: Started after the first has exited
- **GIVEN** the dispatcher was running and was signalled, and has exited
- **WHEN** the dispatcher is started again and card `<id>` is moved to `work`
- **THEN** within 3 seconds the card has a run claimed by `dispatcher`

#### Scenario: Check runs beside a running dispatcher
- **GIVEN** the server is running with board `build`, and the dispatcher is running
- **WHEN** the checker runs `kaban-dispatcher --config C --check`
- **THEN** the exit status is 0 and the dispatcher is still running

### Requirement: Reaching the server at start
At start the dispatcher SHALL send `GET /api/v1/boards` until it gets 200 with a `boards` list, waiting the retry delays of the `server-connection` spec between attempts, for at most `start_timeout` seconds (one attempt when it is 0); then it SHALL exit with status 4 and a `request.failed` line for each attempt.

#### Scenario: Nothing listens
- **GIVEN** `C` with `start_timeout = 1`, and nothing listens on `P`
- **WHEN** the dispatcher is started
- **THEN** it exits with status 4 within 1 plus `request_timeout` plus 2 seconds, and the log has at least one `request.failed` line and a `dispatcher.stopped` line with `exit_status` 4

#### Scenario: The server comes up a little later
- **GIVEN** `C` with `start_timeout = 10`, card `<id>` is in `work` on a server whose data directory is ready, and the server is not running
- **WHEN** the dispatcher is started, and the server is started 2 seconds later
- **THEN** the dispatcher keeps running, and within 5 seconds of the server's start the card has a run claimed by `dispatcher`

#### Scenario: Not a Kaban server
- **GIVEN** `C` with `start_timeout = 1`, pointed at a stand-in server that answers every request with 200 and an HTML page
- **WHEN** the dispatcher is started
- **THEN** it exits with status 4

### Requirement: The identity check
After reaching the server, the dispatcher SHALL send `GET /api/v1/whoami`, with its token when it has one. A 401 SHALL end the start with a `token.refused` line, no `dispatcher.stopping` line, and exit status 5. `"identity": false` SHALL pass. `"identity": true` with an `actor` other than the configured one SHALL be a configuration error (exit 3). Any other answer counts as not reaching the server.

#### Scenario: A token the server does not know
- **GIVEN** the server runs with identity on, `F/d.token` holds a token of the right form that is in no tokens file, named by `server.token_file`, and card `<id>` is in `work`
- **WHEN** the dispatcher is started
- **THEN** it exits with status 5 within 3 seconds, the card has no runs, standard error does not contain the token, and the log has a `token.refused` line and no `dispatcher.stopping` line

#### Scenario: No token while identity is on
- **GIVEN** the server runs with identity on and `C` names no `server.token_file`
- **WHEN** the dispatcher is started
- **THEN** it exits with status 5, and the `token.refused` line's `message` contains `server.token_file`

#### Scenario: The token belongs to another actor
- **GIVEN** the server runs with identity on, `server.token_file` holds the token of `dispatcher-2` while `actor` is `dispatcher`, and card `<id>` is in `work`
- **WHEN** the dispatcher is started
- **THEN** it exits with status 3 within 3 seconds, the card has no runs, and the log has a `config.invalid` line with `key` `"actor"` whose `message` contains both `dispatcher` and `dispatcher-2`

#### Scenario: Identity off passes
- **GIVEN** the server runs with identity off, and the dispatcher runs through a relay that records every request
- **WHEN** the dispatcher is started and 3 seconds pass
- **THEN** it is still running, the relay has seen one `GET /api/v1/whoami`, and the relay has seen no `POST` request

#### Scenario: A server without the identity request
- **GIVEN** `C` with `start_timeout = 1`, and the dispatcher runs through a relay that answers `GET /api/v1/whoami` with 404 and passes every other request
- **WHEN** the dispatcher is started
- **THEN** it exits with status 4 and the log has a `request.failed` line with `path` `"/api/v1/whoami"` and `status` 404

### Requirement: Stopping on a signal
On `SIGTERM` or `SIGINT` the dispatcher SHALL log `dispatcher.stopping`, claim nothing more, end every command it runs ("Ending a command" in `harness-command`), report each run it holds that is still open `failed` with a note that contains `stopped`, make the `failed` moves, and exit.

#### Scenario: Stop with nothing running
- **GIVEN** the dispatcher is running and holds no run
- **WHEN** it is signalled
- **THEN** it exits with status 0 within 2 seconds, and the last log line has `event` `"dispatcher.stopped"` and `exit_status` 0

#### Scenario: Stop with a command running
- **GIVEN** the dispatcher is running, `S` sleeps, and card `<id>` was moved to `work` and its run is `running`
- **WHEN** the dispatcher is signalled
- **THEN** `S` receives `SIGTERM` within 1 second, the dispatcher exits with status 0 within `stop_timeout` seconds, no process of `S`'s process group is left, the run has `state` `"failed"` and a `note` that contains `stopped`, and the card is in `broken`

#### Scenario: Interrupt from the keyboard
- **GIVEN** the dispatcher is running, `S` sleeps, and card `<id>` was moved to `work` and its run is `running`
- **WHEN** the checker sends the dispatcher `SIGINT`
- **THEN** the dispatcher exits with status 0 within `stop_timeout` seconds and the run has `state` `"failed"`

#### Scenario: Nothing new is claimed while stopping
- **GIVEN** `C` with `kill_grace = 4` and `max_parallel = 2` in `stand-in`, the dispatcher is running, `S` ignores `SIGTERM` and sleeps, and card `<id>` was moved to `work` and its run is `running`
- **WHEN** the dispatcher is signalled, and 1 second later card `<id2>` is moved to `work`
- **THEN** `<id2>` has no runs after the dispatcher has exited, and `S` was started exactly once

### Requirement: The stop has a deadline
The dispatcher SHALL exit within `stop_timeout` seconds of the first stop signal. A second stop signal SHALL send `SIGKILL` at once to every command's process group. Runs it could not report by the deadline SHALL each get one `run.unreported` line, and the exit status SHALL then be 1.

#### Scenario: Server gone at the stop
- **GIVEN** `C` with `stop_timeout = 3`, the dispatcher is running, `S` sleeps, card `<id>` was moved to `work` and its run is `running`, and the server is then stopped
- **WHEN** the dispatcher is signalled
- **THEN** `S` is ended, the dispatcher exits with status 1 within 5 seconds, and the log has a `run.unreported` line for the run

#### Scenario: A second signal kills at once
- **GIVEN** `C` with `kill_grace = 20` and `stop_timeout = 30`, the dispatcher is running, `S` ignores `SIGTERM` and sleeps, and its run is `running`
- **WHEN** the dispatcher is signalled, and signalled again 1 second later
- **THEN** `S` is killed within 1 second of the second signal, and the run has `state` `"failed"`

### Requirement: Restart after a crash
A dispatcher killed without a chance to stop leaves its open runs; the next start of a dispatcher with the same actor SHALL report them `failed` as the `run-dispatch` spec states ("Its own runs that it does not hold"), so that no run of it stays open.

#### Scenario: Killed and started again
- **GIVEN** the dispatcher is running, `S` sleeps, card `<id>` was moved to `work` and its run `r1` is `running`, and the dispatcher is then killed with `SIGKILL` and its `S` ended by the checker
- **WHEN** the dispatcher is started again and 5 seconds pass
- **THEN** `r1` has `state` `"failed"` and a `note` that contains `restarted`, the card is in `broken`, and `S` has not been started again

### Requirement: A command left by a killed dispatcher is ended
At any sweep, before it reports `failed` an open run of its own that it does not hold (as restarted or lost), the dispatcher SHALL read its process record (`harness-command`) and end the recorded process group as "Ending a command" states, with a `command.stopping` line with `reason` `restarted` or `lost`, when a process with that `pgid` is alive with a start time equal to `start_time`. A live process with another start time, or a run without a record, SHALL get no signal.

#### Scenario: The old command is ended at the next start
- **GIVEN** `C` with `kill_grace = 1`, the dispatcher is running, `S` sleeps, card `<id>` was moved to `work` and its run `r1` is `running`, and the dispatcher is then killed with `SIGKILL`
- **WHEN** the dispatcher is started again
- **THEN** within 5 seconds `S` records `SIGTERM` and no process of `S`'s process group is left, `r1` has `state` `"failed"` and a `note` that contains `restarted`, the log has a `command.stopping` line for `r1` with `reason` `"restarted"` before its `run.reported` line, and the card is in `broken`
- **AND** the `run.changed` event that ended `r1` came after `S` recorded `SIGTERM`, and the card has no run but `r1` until the owner moves it to `work` again

#### Scenario: A reused process id is left alone
- **GIVEN** the dispatcher is running, `S` sleeps, card `<id>` was moved to `work` and its run `r1` is `running`, the dispatcher is then killed with `SIGKILL` and its `S` ended by the checker, and the checker starts a sleeping process of its own in a process group of its own and writes that group's id into the `pgid` of `r1`'s process record `F/state/processes/build-<id>-r1.json`, keeping `start_time`, whatever second either process started in
- **WHEN** the dispatcher is started again and 5 seconds pass
- **THEN** the checker's process has received no signal and is still running, and `r1` has `state` `"failed"` and a `note` that contains `restarted`

#### Scenario: The old command is ended at a later sweep
- **GIVEN** `C` with `kill_grace = 1`, the dispatcher is running, `S` sleeps, card `<id>` was moved to `work` and its run `r1` is `running`, and the dispatcher is then killed with `SIGKILL`
- **WHEN** the dispatcher is started again through a relay that answers the first request to `GET /api/v1/boards/build/cards` itself with 503 and passes every later request, and `sweep_interval` plus 5 seconds pass
- **THEN** `S` records `SIGTERM` and no process of `S`'s process group is left, `r1` has `state` `"failed"` with a `note` that contains `restarted` or `lost track`, and the `run.changed` event that ended `r1` came after `S` recorded `SIGTERM`

#### Scenario: The old command is ended though its working folder was emptied
- **GIVEN** `C` with `kill_grace = 1`, the dispatcher is running, and `S` deletes everything in its working directory (the run folder) and then sleeps; card `<id>` was moved to `work` and its run `r1` is `running`, and the dispatcher is then killed with `SIGKILL`
- **WHEN** the dispatcher is started again and 5 seconds pass
- **THEN** `S` records `SIGTERM`, no process of `S`'s process group is left, and `r1` has `state` `"failed"` with a `note` that contains `restarted`

### Requirement: A group whose first process has exited
When no process has the recorded `pgid` but a process group of that id still has members, the dispatcher SHALL end that group as "A command left by a killed dispatcher is ended" states only if at least one member's own start time lies between `start_time` and `start_time` plus `max_seconds`. Otherwise it SHALL send no signal, remove the record and log one `command.record-dropped` line at `warn` with `reason` `no-match`.

#### Scenario: A child left in the group while no dispatcher ran
- **GIVEN** `C` with `kill_grace = 1`, the dispatcher is running, `S` starts a child process in its own process group that sleeps, records the child's process id, and exits 0 when it receives `SIGUSR1`; card `<id>` was moved to `work` and its run `r1` is `running`; the dispatcher is then killed with `SIGKILL`, and the checker then sends `S` `SIGUSR1` and waits until `S` has exited
- **WHEN** the dispatcher is started again and 5 seconds pass
- **THEN** the child process, started during `S`'s life, is not running, and `r1` has `state` `"failed"` with a `note` that contains `restarted`

#### Scenario: A group whose members started too late is left alone
- **GIVEN** card `<id>` is in `work` with run `r1` claimed through the API by `dispatcher`; the checker has started a process group of its own whose first process has exited and whose one member sleeps, and has written `F/state/processes/build-<id>-r1.json` with that group's id as `pgid`, a `start_time` 86,400 seconds before the member's start and `max_seconds` 21
- **WHEN** the dispatcher is started and 5 seconds pass
- **THEN** the member has received no signal and is still running, the record file no longer exists, the log has one `command.record-dropped` line with `reason` `"no-match"`, and `r1` has `state` `"failed"` with a `note` that contains `restarted`

### Requirement: Records left from an earlier life
At start, after the identity check and before the first claim, the dispatcher SHALL read every record in `<state_dir>/processes/`. A record whose run is open and its own is left to the sweep. Otherwise (the run ended, is another's, or its card, board or run is gone) it SHALL end the recorded process when alive and matching, logging `command.stopping` with `reason` `restarted`, and remove the record. A record whose run cannot be read for passing trouble SHALL be kept for the next sweep.

#### Scenario: A command whose run the owner ended meanwhile
- **GIVEN** `C` with `kill_grace = 1`, the dispatcher is running, `S` sleeps, card `<id>` was moved to `work` and its run `r1` is `running`, the dispatcher is then killed with `SIGKILL`, and the owner then reports `failed` on `r1` directly to the server with the note `Stop.`
- **WHEN** the dispatcher is started again and 5 seconds pass
- **THEN** `S` records `SIGTERM` and no process of `S`'s process group is left, `F/state/processes/build-<id>-r1.json` no longer exists, and `r1` still has `note` `"Stop."` and `ended_by` `"owner"`

#### Scenario: A command that reported and kept running
- **GIVEN** `C` with `kill_grace = 1` and `exit_grace = 30`, the dispatcher is running, `S` reports `done` and then sleeps, card `<id>` was moved to `work`, and once `r1` is `done` and before the card has moved the dispatcher is killed with `SIGKILL`
- **WHEN** the dispatcher is started again and 5 seconds pass
- **THEN** `S` records `SIGTERM` and no process of `S`'s process group is left, the record file no longer exists, `r1` still has `state` `"done"` and `ended_by` `"agent:stand-in"`, and the card is in `review`, moved by `dispatcher`

### Requirement: A record that names the dispatcher is invalid
A record whose `pgid` is not an integer above 1, or equals the dispatcher's own process group, its own process id or its parent's process group, SHALL be invalid: nothing SHALL be signalled, the record SHALL be removed with one `command.record-dropped` line at `warn` with `reason` `invalid`, and its run SHALL be handled as if it had no record.

#### Scenario: A record naming the group the dispatcher runs in
- **GIVEN** card `<id>` is in `work` with run `r1` claimed through the API by `dispatcher`, and the checker, which starts the dispatcher in its own process group, has written `F/state/processes/build-<id>-r1.json` with its own process group's id as `pgid`, its own start time as `start_time` and `max_seconds` 21
- **WHEN** the dispatcher is started and 5 seconds pass
- **THEN** the checker has received no signal, the dispatcher is still running, the record file no longer exists, the log has one `command.record-dropped` line with `reason` `"invalid"`, and `r1` has `state` `"failed"` with a `note` that contains `restarted`

### Requirement: Exit statuses
The exit status SHALL be 0 after a stop in which every run held was reported, had ended, or had its report refused, after a clean `--check`, and for `--help` and `--version`; 1 after a stop with a run left unreported; 2 for a usage error; 3 for a configuration error, including a token of another actor, a file others may read, and a state directory in use; 4 when the server was not reached at start; 5 when the server refused the token; 6 when `--check` found a problem on the server's side.

#### Scenario: Statuses are distinct
- **WHEN** the checker runs `kaban-dispatcher --nonsense`, then the dispatcher with `C` lacking `actor`, then the dispatcher with `start_timeout = 0` while nothing listens on `P`
- **THEN** the exit statuses are 2, 3 and 4

### Requirement: Check mode
With `--check`, the dispatcher SHALL validate the configuration, reach the server once, make the identity check, read every served board and its workflow, log one `check.ok`, `check.problem` or `check.note` line per finding, and exit. It SHALL send no `POST`, start no command and create no folder; it SHALL append its lines to `log_file` when set, creating the file if missing.

#### Scenario: A clean check
- **GIVEN** the server is running with board `build`, card `<id>` is in `work`, and the dispatcher runs through a relay that records every request
- **WHEN** the checker runs `kaban-dispatcher --config C --check`
- **THEN** the exit status is 0 within 5 seconds, the relay has seen no `POST` request, the card has no runs, `S` has not been started, the folder `F/state` does not exist, and the log has a `check.ok` line for board `build`

#### Scenario: Check writes to the log file
- **GIVEN** the server is running with board `build`, `C` has `log_file = "check.log"`, and `F/check.log` does not exist
- **WHEN** the checker runs `kaban-dispatcher --config C --check`
- **THEN** the exit status is 0, `F/check.log` exists and its lines equal the lines of standard error, and the folder `F/state` does not exist

#### Scenario: A served lane whose skill is missing
- **GIVEN** the server is running with board `build`, and `F/skills/do-work.md` does not exist
- **WHEN** the checker runs `kaban-dispatcher --config C --check`
- **THEN** the exit status is 6 and the log has a `check.problem` line with `board` `"build"`, `lane` `"work"` and `reason` `"skill-missing"`

#### Scenario: A named board that does not exist
- **GIVEN** the server is running and `C` has `boards = ["build", "nosuch"]`
- **WHEN** the checker runs `kaban-dispatcher --config C --check`
- **THEN** the exit status is 0, and the log has a `check.note` line with `board` `"nosuch"` and `reason` `"board-missing"` and no `check.problem` line

#### Scenario: The actor is not a dispatcher where a lane is served
- **GIVEN** the server is running with board `build`, and `C` has `actor = "dispatcher-3"`
- **WHEN** the checker runs `kaban-dispatcher --config C --check`
- **THEN** the exit status is 6 and the log has a `check.problem` line with `board` `"build"` and `reason` `"not-dispatcher"`

#### Scenario: A profile no lane uses is only noted
- **GIVEN** the server is running with board `build`, and `C` has a second profile `unused` like `stand-in`
- **WHEN** the checker runs `kaban-dispatcher --config C --check`
- **THEN** the exit status is 0 and the log has a `check.note` line with `profile` `"unused"` and `reason` `"profile-unused"`

#### Scenario: Check with the server down
- **GIVEN** nothing listens on `P`
- **WHEN** the checker runs `kaban-dispatcher --config C --check`
- **THEN** the exit status is 4 within `request_timeout` plus 2 seconds

#### Scenario: Check with a refused token
- **GIVEN** the server runs with identity on and `C` names no `server.token_file`
- **WHEN** the checker runs `kaban-dispatcher --config C --check`
- **THEN** the exit status is 5

### Requirement: The README states the same-user limit
The repository's `README.md` SHALL say that the command runs as the user who runs the dispatcher and can read whatever that user can, the dispatcher's own token and other profiles' tokens included; that the reporter token is not a security boundary; and that an agent that is not trusted must run in a sandbox or as another user, which this version does not provide.

#### Scenario: The limit is written down
- **WHEN** the checker reads `README.md` at the repository's root
- **THEN** it holds a section that says the command runs as the dispatcher's user and can read that user's files and the dispatcher's token, contains `not a security boundary`, and names a sandbox or another user as needed for an agent that is not trusted
