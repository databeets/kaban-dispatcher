# run-outcomes Specification

## Purpose

Turns the end of each run the dispatcher holds into the board's next step: it reports `failed`, with a note saying why, when the command ended without an outcome, and once a run has its outcome it makes the move the workflow's `outcomes` name, leaving the card where it is when they name none. The agent reports its own outcome; the dispatcher never judges the work. The server, board `build`, workflow `W`, `F`, `C`, `S`, the relay and "card `<id>` in `work`" are as defined in the `run-dispatch` spec.

## Requirements

### Requirement: The agent's outcome is taken as reported
The dispatcher SHALL take a run's outcome from the run as the server holds it once the command has ended, and SHALL NOT change an outcome that was already reported.

#### Scenario: Done stays done
- **GIVEN** the dispatcher is running and `S` reports `done` with the note `All good.`
- **WHEN** card `<id>` is moved to `work` and 3 seconds pass
- **THEN** the run has `state` `"done"`, `ended_by` `"agent:stand-in"` and `note` `"All good."`, and the server emitted exactly three `run.changed` events for it: `claimed`, `running` and `done`

### Requirement: Done is moved where the workflow says
When a run the dispatcher holds has ended `done`, `needs-input` or `failed` by a report, and its command has ended, the dispatcher SHALL move the card, as its actor, to the lane the workflow's `outcomes` name for the run's lane and that outcome, within 3 seconds of the command's end.

#### Scenario: Done goes to review
- **GIVEN** the dispatcher is running and `S` reports `done`
- **WHEN** card `<id>` is moved to `work`
- **THEN** within 3 seconds of `S`'s exit the card is in `review`, and the `card.moved` event for it has `from` `"work"`, `lane` `"review"` and `actor` `"dispatcher"`
- **AND** the log has a `card.moved` line with `outcome` `"done"`, `from` `"work"` and `to` `"review"`

#### Scenario: Needs input goes to asked
- **GIVEN** the dispatcher is running and `S` adds a question comment to its card and reports `needs-input` naming it
- **WHEN** card `<id>` is moved to `work`
- **THEN** within 3 seconds of `S`'s exit the card is in `asked`

#### Scenario: Failed by the agent goes to broken
- **GIVEN** the dispatcher is running and `S` reports `failed`
- **WHEN** card `<id>` is moved to `work`
- **THEN** within 3 seconds of `S`'s exit the card is in `broken`

### Requirement: The move waits for the command
The dispatcher SHALL make the outcome move only after the run's command has ended.

#### Scenario: Reported, then still running
- **GIVEN** `C` with `exit_grace = 3`, the dispatcher is running, and `S` reports `done`, then waits 2 seconds and exits 0
- **WHEN** card `<id>` is moved to `work`
- **THEN** the card is still in `work` 1 second after the report, and is in `review` within 3 seconds of `S`'s exit

### Requirement: No move named
When the workflow names no lane for the run's lane and outcome, the run's lane included when a replaced workflow has made it a lane of another kind, the dispatcher SHALL leave the card where it is and log one `move.skipped` line with `reason` `no-target`.

#### Scenario: Failed with no failed lane
- **GIVEN** board `build` was created with `W` in which `outcomes.work` has no `failed` key, the dispatcher is running, and `S` reports `failed`
- **WHEN** card `<id>` is moved to `work` and 4 seconds pass
- **THEN** the card is still in `work` at `revision` 2, and the log has a `move.skipped` line for it with `outcome` `"failed"` and `reason` `"no-target"`

#### Scenario: The lane stopped being an agent lane during the run
- **GIVEN** the dispatcher is running, and `S` waits until the owner has replaced the workflow of `build` with `W` in which the lane `work` has kind `gate`, no skill, no runner and no `outcomes`, and then reports `done`
- **WHEN** card `<id>` is moved to `work`, and the owner then replaces the workflow
- **THEN** the run has `state` `"done"` and `ended_by` `"agent:stand-in"`, 3 seconds after `S`'s exit the card is still in `work`, and the log has a `move.skipped` line for it with `outcome` `"done"` and `reason` `"no-target"`

### Requirement: The move uses the workflow as it is
The dispatcher SHALL read the board's workflow when it makes an outcome move, and SHALL use the `outcomes` read then.

#### Scenario: Outcomes changed during the run
- **GIVEN** the dispatcher is running, and `S` waits until the owner has replaced the workflow of `build` with `W` in which `outcomes.work.done` is `"asked"`, and then reports `done`
- **WHEN** card `<id>` is moved to `work`, and the owner then replaces the workflow
- **THEN** within 3 seconds of `S`'s exit the card is in `asked`

### Requirement: The move names the visit
The outcome move SHALL name the run's `lane_revision` and no `revision`, and SHALL be sent once. An edit or comment on the card since the claim SHALL NOT stop it. Only a 409 answer for a stale `lane_revision` (its body holds `card`, or `reason` `lane-revision`) SHALL mean the card has left that visit: the dispatcher SHALL log one `move.skipped` line with `reason` `card-elsewhere` and do nothing more.

#### Scenario: The agent edits the card after reporting
- **GIVEN** the dispatcher is running, and `S` reports `done`, then edits its card's title through the API, and exits 0
- **WHEN** card `<id>` is moved to `work`
- **THEN** within 3 seconds of `S`'s exit the card is in `review` with the new title, and the move request carried `lane_revision` 2

#### Scenario: Moved by the owner after the report
- **GIVEN** the dispatcher is running, and `S` reports `done`, then waits until the owner has moved its card to `todo`, and exits 0
- **WHEN** card `<id>` is moved to `work`, and after the report the owner moves it to `todo`
- **THEN** 3 seconds after `S`'s exit the card is still in `todo`, and the log has a `move.skipped` line for it with `outcome` `"done"` and `reason` `"card-elsewhere"`

### Requirement: A card that left the lane
When the run ended with `end_reason` `card-moved`, the dispatcher SHALL NOT try a move, and SHALL log one `move.skipped` line with `reason` `card-moved`.

#### Scenario: Pulled back by the owner
- **GIVEN** the dispatcher is running and `S` sleeps, and card `<id>` was moved to `work` and its run is `running`
- **WHEN** the owner moves the card to `todo`, and 5 seconds pass
- **THEN** the card is in `todo`, the run has `state` `"failed"` and `end_reason` `"card-moved"`, and the log has a `move.skipped` line with `reason` `"card-moved"`

### Requirement: A refused move is only logged
A move the server refuses for any other reason, any other 409 included (no transition allows it, or `reason` `file-changed`), SHALL be logged as one `move.refused` line at `warn` with the answer's `status`, its `reason` when present (else `null`) and its `error` text in `message`. The card SHALL be left where it is, the move SHALL NOT be tried again, and the dispatcher SHALL keep running.

#### Scenario: The actor lost its kind during the run
- **GIVEN** the dispatcher is running, and `S` waits until the owner has replaced the workflow of `build` with `W` in which `actors.dispatcher` is `["dispatcher-2"]`, and then reports `done`
- **WHEN** card `<id>` is moved to `work`, and the owner then replaces the workflow
- **THEN** 4 seconds after `S`'s exit the card is still in `work`, the log has a `move.refused` line for it with `status` 403, and the dispatcher is still running

#### Scenario: No transition allows the move
- **GIVEN** the dispatcher is running through a relay that records every request and answers each move request for a card of `build` itself, without passing it on, with 409 and a JSON body holding only `error` (as the server answers a move no transition allows; the server accepts no workflow whose outcomes name such a move, so only a replacement between the dispatcher's read of the workflow and its move can cause it), and `S` reports `done`
- **WHEN** the owner moves card `<id>` to `work` directly on the server
- **THEN** 4 seconds after `S`'s exit the card is still in `work`, the relay has seen exactly one move request for `<id>`, the log has exactly one `move.refused` line for it, with `level` `"warn"`, `outcome` `"done"`, `to` `"review"`, `status` 409 and `reason` `null`, no `move.skipped` line for it, and the dispatcher is still running

### Requirement: Failed when the command ends without an outcome
When the command of a run it holds has ended and the run is still open, the dispatcher SHALL report it `failed`, as its actor, with a note, and then make the `failed` move. An unexpected error of the dispatcher while it holds a run SHALL be caught: one `run.internal-error` line at `error` (`error_type`, `error`), the command, if started, ended as on a stop, and the run reported `failed` with a note that contains `internal error`.

#### Scenario: Non-zero exit without a report
- **GIVEN** the dispatcher is running and `S` exits 3
- **WHEN** card `<id>` is moved to `work`
- **THEN** within 3 seconds of `S`'s exit the run has `state` `"failed"`, `ended_by` `"dispatcher"` and `cost_usd` `null`, and the card is in `broken`

#### Scenario: Zero exit without a report
- **GIVEN** the dispatcher is running and `S` exits 0
- **WHEN** card `<id>` is moved to `work`
- **THEN** within 3 seconds of `S`'s exit the run has `state` `"failed"` and a `note` that contains `exit status 0`

### Requirement: Notes say why
Every note the dispatcher writes SHALL start with `kaban-dispatcher: ` and contain: `exit status <n>` for an exit without an outcome, `signal <NAME>` for a command killed by a signal, `time limit` for a command past `timeout`, `could not be started`, `stopped` when the dispatcher stopped, `restarted`, `lost track` for a run it no longer holds, `internal error` for an error of its own while it held the run, or `refused a read` and the status for a read the server refused.

#### Scenario: Note for an exit status
- **GIVEN** the dispatcher is running and `S` exits 3
- **WHEN** card `<id>` is moved to `work` and 3 seconds pass
- **THEN** the run's `note` starts with `kaban-dispatcher: ` and contains `exit status 3`

#### Scenario: Note for a signal
- **GIVEN** the dispatcher is running and `S` sends itself `SIGKILL`
- **WHEN** card `<id>` is moved to `work` and 3 seconds pass
- **THEN** the run's `note` starts with `kaban-dispatcher: ` and contains `signal SIGKILL`

### Requirement: An outcome that arrives meanwhile
When a `failed` report of the dispatcher is refused because the run has already ended, the dispatcher SHALL read the run and handle the outcome it holds.

#### Scenario: Owner and dispatcher end the same run
- **GIVEN** `C` with `request_timeout = 5`, the dispatcher runs through a relay that holds each `report` request with `state` `failed` for 2 seconds before passing it on, and `S` exits 3
- **WHEN** card `<id>` is moved to `work`, and as soon as the relay has received the dispatcher's `failed` report (which it holds) the owner reports `failed` on the run directly to the server with the note `Stop.`
- **THEN** the run has `note` `"Stop."` and `ended_by` `"owner"`, the log has a `report.refused` line for the run with `status` 409 and `reason` `"run-ended"`, and within 5 seconds of `S`'s exit the card is in `broken`

### Requirement: A refused report is only logged
A report of the dispatcher answered 403 or 404 SHALL be logged as one `report.refused` line at `warn` with the answer's `status`, SHALL NOT be sent again, and the dispatcher SHALL NOT report that run again in its life, the lost-run rule included; the card SHALL be left where it is. Such a refusal SHALL NOT make a later clean stop exit with other than 0; `run.unreported` SHALL be written only for a run left unreported at the stop deadline.

#### Scenario: The failed report is refused
- **GIVEN** the dispatcher runs through a relay that records every request and answers every `report` request with `state` `failed` itself, without passing it on, with 403 and `{"error": "not allowed"}`, and `S` exits 3
- **WHEN** card `<id>` is moved to `work`, 6 seconds pass, covering at least two sweeps, and the dispatcher is signalled
- **THEN** the relay has seen exactly one `report` request with `state` `failed` for the run, the log has exactly one `report.refused` line for it, with `level` `"warn"` and `status` 403, and no `run.unreported` line, the card is still in `work`, and the exit status is 0

### Requirement: Outcomes nobody moved are caught up
At every sweep, for a card in a served lane whose `run`, as the card list shows it, was claimed by the dispatcher's actor, has ended and is not held, and whose outcome it has not handled, the dispatcher SHALL read the run and make that outcome's move once in its life; a run that ended with `end_reason` `card-moved` (the card stayed because the move failed) SHALL get `move.skipped` `card-moved` instead.

#### Scenario: Done reported while no dispatcher ran
- **GIVEN** card `<id>` is in `work` with run `r1`, claimed through the API by `dispatcher` with `"reporter": "agent:stand-in"` and reported `done` by `agent:stand-in`
- **WHEN** the dispatcher is started and 5 seconds pass
- **THEN** the card is in `review`, moved by `dispatcher`, and `S` has not been started

#### Scenario: A run ended by a failed move is not caught up
- **GIVEN** card `<id>` is in `work` with run `r1`, claimed through the API by `dispatcher`, which ended `failed` with `end_reason` `card-moved` while the owner's move of the card to `todo` failed, so the card stayed in `work`
- **WHEN** the dispatcher is started and 5 seconds pass
- **THEN** the card is still in `work` at the same `revision`, `S` has not been started, and the log has a `move.skipped` line for it with `reason` `"card-moved"`

### Requirement: The dispatcher reports no cost
The dispatcher's own `failed` reports SHALL carry no `cost_usd` and no `question`.

#### Scenario: No cost on a timeout
- **GIVEN** `C` with `timeout = 1` in `stand-in`, the dispatcher is running, and `S` sleeps
- **WHEN** card `<id>` is moved to `work` and 5 seconds pass
- **THEN** the run has `state` `"failed"`, `cost_usd` `null` and `question` `null`
