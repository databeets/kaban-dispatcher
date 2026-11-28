# Spec Delta

## Purpose

Decides which cards the dispatcher claims and when: only cards in `agent` lanes whose runner it serves, on boards it serves, found by events and by sweeps, never twice for one visit to a lane, never while blocked or without a free slot, and with its own runs that it no longer holds cleared.

Fixture shared by every `dispatcher-*`, `run-*`, `harness-command` and `server-connection` spec. "The server" is a Kaban server started by its documented command on a free port `P` with an empty data directory and identity off, unless a scenario says otherwise. Workflow `W` is `{"start": "todo", "lanes": [{"slug": "todo", "name": "To do", "kind": "queue"}, {"slug": "work", "name": "Work", "kind": "agent", "skill": "do-work", "runner": "stand-in"}, {"slug": "other", "name": "Other", "kind": "agent", "skill": "do-work", "runner": "elsewhere"}, {"slug": "review", "name": "Review", "kind": "gate"}, {"slug": "asked", "name": "Asked", "kind": "gate"}, {"slug": "broken", "name": "Broken", "kind": "gate"}, {"slug": "done", "name": "Done", "kind": "done"}], "transitions": [{"from": "*", "to": "*", "by": ["owner", "dispatcher"]}], "actors": {"owner": ["owner"], "dispatcher": ["dispatcher", "dispatcher-2"]}, "outcomes": {"work": {"done": "review", "needs-input": "asked", "failed": "broken"}}}`. Board `build` is created on the server by `owner` with `W`. "Card `<id>` in `work`" means a card created on `build` by `owner` and then moved to `work` by `owner`, so its `lane_revision` is 2; a second such card is `<id2>`, created after `<id>`.

`F` is a new empty folder holding the configuration file `C` (`F/dispatcher.toml`, mode 0600, as every configuration and token file a scenario writes unless it says otherwise) and the folder `F/skills` with the file `do-work.md`, whose content is `Do the work.` and a line feed. `S` is a stand-in program of the checker's, named by an absolute path, that records its arguments, environment, working directory, process group, standard input, the files its environment names and every signal it receives, and then acts as the scenario says. "`S` reports `<state>`" means it reports that outcome on its run through the Kaban API (or the `kaban` client) with the actor and token in its environment, and then exits 0; "`S` exits `<n>`" means it exits with that status without reporting; "`S` sleeps" means it waits until it is ended. `C` is:

```
actor = "dispatcher"

[server]
url = "http://127.0.0.1:P"

[timing]
sweep_interval = 2
request_timeout = 2
retry_initial = 0.2
retry_max = 1
start_timeout = 5
kill_grace = 1
exit_grace = 1
stop_timeout = 10

[profiles.stand-in]
command = ["S", "{card}", "{run}"]
reporter = "agent:stand-in"
timeout = 20
```

"The dispatcher" is `kaban-dispatcher --config C`, started with `F` as its working directory, and "the log" is what it writes on standard error. "A relay" is a small HTTP proxy of the checker's between the dispatcher and the server, which forwards requests and can hold, drop or refuse them as a scenario says, with `server.url` pointing at the relay.

## ADDED Requirements

### Requirement: Served lanes
A lane SHALL be served when its board is served, its kind is `agent`, and its `runner` equals the name of one of the configuration's profiles exactly, letter case included. The dispatcher SHALL claim runs only for cards in served lanes. It SHALL report on and move only runs whose `claimed_by` is its own actor and those runs' cards, and SHALL NOT comment on or edit any card.

#### Scenario: A card in a queue lane is left alone
- **GIVEN** the dispatcher is running and a card was created on `build` and left in `todo`
- **WHEN** 5 seconds pass
- **THEN** the card has no runs, its `revision` is still 1, and `S` has not been started

#### Scenario: A lane for another runner is left alone
- **GIVEN** the dispatcher is running
- **WHEN** a card on `build` is moved to `other`, whose runner `elsewhere` is not a profile of `C`, and 5 seconds pass
- **THEN** the card has no runs and `S` has not been started

#### Scenario: Runner names are compared exactly
- **GIVEN** `C` with the profile named `Stand-in` instead of `stand-in`, and the dispatcher is running
- **WHEN** card `<id>` is moved to `work` and 5 seconds pass
- **THEN** the card has no runs and `S` has not been started

### Requirement: Served boards
When the configuration names `boards`, the dispatcher SHALL serve exactly those boards. When it names none, it SHALL serve every board on the server, including boards created while it runs.

#### Scenario: A board not named is left alone
- **GIVEN** `C` with `boards = ["build"]`, board `spare` was created with `W`, and the dispatcher is running
- **WHEN** a card on `spare` is moved to `work` and 5 seconds pass
- **THEN** that card has no runs and `S` has not been started

#### Scenario: A board created while running is served
- **GIVEN** `C` names no `boards` and the dispatcher is running
- **WHEN** board `later` is created with `W` and a card on it is moved to `work`
- **THEN** within 3 seconds of the move the card has a run `r1` with `claimed_by` `"dispatcher"`

### Requirement: Only where the actor is a dispatcher
On a served board whose workflow does not list the dispatcher's actor under `actors.dispatcher`, the dispatcher SHALL claim nothing, and SHALL log one `board.skipped` line with `reason` `not-dispatcher` for each version of that workflow it reads.

#### Scenario: Actor not listed
- **GIVEN** `C` with `actor = "dispatcher-3"`, and the dispatcher is running
- **WHEN** card `<id>` is moved to `work` and 5 seconds pass
- **THEN** the card has no runs, and the log has exactly one `board.skipped` line with `board` `"build"` and `reason` `"not-dispatcher"`

### Requirement: Claim when a card enters a served lane
When a `card.moved` event shows a card entering a served lane, the dispatcher SHALL claim a run for it within 3 seconds of the event if the card may be claimed ("Which cards are claimed"), with its actor, the event's `revision` as `lane_revision`, and the profile's `reporter`.

#### Scenario: A card moved into the lane is claimed
- **GIVEN** the dispatcher is running
- **WHEN** card `<id>` is moved to `work`
- **THEN** within 3 seconds the card has exactly one run, `r1`, with `lane` `"work"`, `lane_revision` 2, `runner` `"stand-in"`, `skill` `"do-work"`, `claimed_by` `"dispatcher"` and `reporter` `"agent:stand-in"`
- **AND** `S` has been started exactly once

### Requirement: Sweeps
The dispatcher SHALL sweep every served board for cards that may be claimed: once at start-up, after every reconnect of the event stream, every `timing.sweep_interval` seconds, whenever one of its runs finishes, and for one board whenever that board's workflow is replaced or one of its cards enters a lane of kind `done`.

#### Scenario: Cards waiting at start-up are found
- **GIVEN** card `<id>` is in `work` before the dispatcher is started
- **WHEN** the dispatcher is started
- **THEN** within 5 seconds of the start the card has a run `r1` claimed by `dispatcher`

#### Scenario: The interval sweep finds what no event announced
- **GIVEN** `F/skills/do-work.md` does not exist, the dispatcher is running, and card `<id>` was moved to `work` and was not claimed
- **WHEN** the file `F/skills/do-work.md` is created
- **THEN** within `sweep_interval` plus 3 seconds the card has a run `r1` claimed by `dispatcher`

#### Scenario: A replaced workflow is swept at once
- **GIVEN** `C` with `sweep_interval = 600`, the dispatcher is running, and card `<id>` is in `other`
- **WHEN** the owner replaces the workflow of `build` with `W` in which the lane `other` has the runner `stand-in`
- **THEN** within 3 seconds of the replacement the card has a run `r1` with `lane` `"other"` claimed by `dispatcher`

### Requirement: Which cards are claimed
A card in a served lane SHALL be claimed only when its `run`, as the card list shows it, is `null` (it has no run for its current visit to the lane), it is not blocked, its lane's skill can be found ("Skills"), a slot is free ("Runs in progress"), and the dispatcher is not stopping. Candidates SHALL be found from the boards' card lists alone.

#### Scenario: A card with an open run of another claimer
- **GIVEN** card `<id>` is in `work` with run `r1` claimed through the API by `dispatcher-2`
- **WHEN** the dispatcher is started and 5 seconds pass
- **THEN** the card has exactly one run, `r1` is still `claimed` with `claimed_by` `"dispatcher-2"`, and `S` has not been started

### Requirement: One attempt per lane visit
The dispatcher SHALL NOT claim a card whose `run` is not `null`, whether that run is open, `done`, `needs-input` or `failed`, and SHALL log one `card.skipped` line with `reason` `has-run` for it unless it holds that run, its own finished run included. It SHALL send at most one claim per board, card and `lane_revision`, apart from "A claim without an answer", "A claim given up is made again" and claims refused as `blocked`. A new attempt needs a new visit.

#### Scenario: A failed run is not retried
- **GIVEN** card `<id>` is in `work` with run `r1`, claimed through the API by `dispatcher-2` and reported `failed` by it
- **WHEN** the dispatcher is started and 6 seconds pass, covering at least two sweeps
- **THEN** the card has exactly one run, `S` has not been started, and the log has exactly one `card.skipped` line with `card` `"<id>"`, `lane_revision` 2 and `reason` `"has-run"`

#### Scenario: A command that failed is not started again
- **GIVEN** board `build` was created with `W` without its `outcomes` block, so a card whose run fails stays in `work`; the dispatcher is running and `S` exits 3
- **WHEN** card `<id>` is moved to `work`, its run ends `failed`, and 6 seconds pass
- **THEN** the card has exactly one run and `S` has been started exactly once

#### Scenario: Its own finished run is skipped once
- **GIVEN** board `build` was created with `W` without its `outcomes` block, the dispatcher is running and `S` reports `done`
- **WHEN** card `<id>` is moved to `work` and 7 seconds pass, covering at least three sweeps
- **THEN** the card is still in `work` with exactly one run, and the log has exactly one `card.skipped` line for `<id>`, with `lane_revision` 2 and `reason` `"has-run"`

#### Scenario: A new visit to the lane is a new attempt
- **GIVEN** the dispatcher is running, `S` reports `failed`, and card `<id>`, moved to `work`, had run `r1`, which ended `failed`, and was then moved to `broken`
- **WHEN** the owner moves the card to `work` again
- **THEN** within 3 seconds the card has a run `r2` with `lane_revision` 4, and `S` has been started twice in all

### Requirement: Blocked cards wait
A card that depends on a card whose lane is not of kind `done` SHALL NOT be claimed, and SHALL get one `card.skipped` line with `reason` `blocked`. Once all its dependencies are in `done` lanes, it SHALL be claimed within 3 seconds of the move or edit that unblocked it.

#### Scenario: Blocked, then claimed
- **GIVEN** the dispatcher is running, card `<a>` on `build` is in `todo`, and card `<id>` was created on `build` with `"depends_on": ["<a>"]` and moved to `work`
- **WHEN** 5 seconds pass, and then the owner moves `<a>` to `done`
- **THEN** during the 5 seconds `<id>` has no runs and the log has a `card.skipped` line for it with `reason` `"blocked"`
- **AND** within 3 seconds of the move of `<a>` the card `<id>` has a run `r1`

#### Scenario: Unblocked by an edit
- **GIVEN** the dispatcher is running, card `<a>` on `build` is in `todo`, and card `<id>` with `"depends_on": ["<a>"]` is in `work` with no runs
- **WHEN** the owner edits `<id>` with `"depends_on": []`
- **THEN** within 3 seconds of the edit `<id>` has a run `r1`

### Requirement: A refused claim is not an error
A claim the server refuses SHALL be logged as one `claim.refused` line with the answer's status and, when given, its `reason`, SHALL start nothing, and the dispatcher SHALL keep running. It SHALL NOT claim that card again at the same `lane_revision`, except after `reason` `blocked`, when a later sweep MAY claim it again.

#### Scenario: Two dispatchers, one start
- **GIVEN** a second folder `F2` with a configuration like `C` but `actor = "dispatcher-2"`, the same profile `stand-in` and the same `S`, and both dispatchers are running
- **WHEN** card `<id>` is moved to `work`, `S` reports `done`, and 5 seconds pass
- **THEN** the card has exactly one run, `S` has been started exactly once, and the card is in `review`
- **AND** exactly one of the two logs has a `run.claimed` line for `<id>`, and the other has either a `claim.refused` line for `<id>` with `status` 409 and `reason` `"run-exists"` or a `card.skipped` line for `<id>` with `reason` `"has-run"`

#### Scenario: Claim refused for a dependency the dispatcher did not see
- **GIVEN** the dispatcher runs through a relay that answers every `GET /api/v1/boards/build/cards` with the server's list in which every card's `depends_on` is `[]`, card `<a>` on `build` is in `todo`, and card `<id>` was created with `"depends_on": ["<a>"]`
- **WHEN** card `<id>` is moved to `work` and 6 seconds pass
- **THEN** the card has no runs, `S` has not been started, the dispatcher is still running, the relay has seen at most one claim for `<id>` per sweep, and the log has exactly one `claim.refused` line for `<id>`, with `status` 409 and `reason` `"blocked"`

### Requirement: Runs in progress
A run SHALL count as in progress from its claim until its command has ended and its outcome move was made or skipped. At most `max_runs` runs in all, and at most `max_parallel` runs of one profile, SHALL be in progress at once. A card not claimed for want of a slot SHALL get one `card.skipped` line with `reason` `no-slot`.

#### Scenario: One run of a profile at a time
- **GIVEN** the dispatcher is running and `S` sleeps
- **WHEN** card `<id>` and then card `<id2>` are moved to `work`, and 5 seconds pass
- **THEN** `<id>` has an open run, `<id2>` has no runs, and the log has a `card.skipped` line for `<id2>` with `reason` `"no-slot"`

#### Scenario: The next card is claimed when a slot frees
- **GIVEN** the scenario above, with `<id>` running and `<id2>` waiting
- **WHEN** the owner reports `failed` on `<id>`'s run, so that its `S` is ended
- **THEN** within `exit_grace` plus `kill_grace` plus 3 seconds of the report `<id2>` has a run `r1`

#### Scenario: The limit in all
- **GIVEN** `C` with `max_runs = 1`, `max_parallel = 2` in `stand-in`, and a second profile `elsewhere` like `stand-in`; the dispatcher is running and `S` sleeps
- **WHEN** card `<id>` is moved to `work` and a second card to `other`, and 5 seconds pass
- **THEN** exactly one of the two cards has a run, and `S` has been started exactly once

### Requirement: Oldest card first
When several cards may be claimed at once, the dispatcher SHALL take them by board key in ascending order, and on one board by ascending card number.

#### Scenario: The oldest waiting card is taken
- **GIVEN** three cards on `build` were moved to `work` in the order newest, oldest, middle, before the dispatcher is started, and `S` sleeps
- **WHEN** the dispatcher is started and 5 seconds pass
- **THEN** only the card with the lowest number has a run

### Requirement: Skills
A lane's skill SHALL be the file `<skills_dir>/<skill>.md`, read for each claim. A skill name that is not a safe file name (ASCII letters and digits, `.`, `_` and `-` only, not starting with `.`, not holding `..`), or a file that is missing, not a regular file, unreadable or larger than 1,048,576 bytes, SHALL count as missing.

#### Scenario: A missing skill is not claimed
- **GIVEN** `F/skills/do-work.md` does not exist and the dispatcher is running
- **WHEN** card `<id>` is moved to `work` and 5 seconds pass
- **THEN** the card has no runs, `S` has not been started, and the log has exactly one `card.skipped` line for `<id>` with `reason` `"skill-missing"`

#### Scenario: A skill name that leaves the folder
- **GIVEN** the workflow of `build` is `W` in which the lane `work` has the skill `../dispatcher`, and the dispatcher is running
- **WHEN** card `<id>` is moved to `work` and 5 seconds pass
- **THEN** the card has no runs and the log has a `card.skipped` line for `<id>` with `reason` `"skill-missing"`

#### Scenario: A skill name with a letter outside ASCII
- **GIVEN** the workflow of `build` is `W` in which the lane `work` has the skill `d` U+00F6 `-work`, a file of that name and `.md` exists in `F/skills`, and the dispatcher is running
- **WHEN** card `<id>` is moved to `work` and 5 seconds pass
- **THEN** the card has no runs and the log has a `card.skipped` line for `<id>` with `reason` `"skill-missing"`

### Requirement: A missing skill is waited for
A card not claimed because its skill is missing SHALL be claimed by a later sweep once the skill can be found, if it may still be claimed. A lane with no skill SHALL NOT count as missing one.

#### Scenario: A lane with no skill is claimed
- **GIVEN** the workflow of `build` is `W` in which the lane `work` has no skill, and the dispatcher is running
- **WHEN** card `<id>` is moved to `work`
- **THEN** within 3 seconds the card has a run `r1` with `skill` `null`, and `S` has been started

### Requirement: Its own runs that it does not hold
At every sweep, the dispatcher SHALL report `failed` every run that a card on any board the server lists shows as its `run`, open, with `claimed_by` its actor, and not held, with a note saying it restarted (at the start-up sweep) or lost track of the run (later), except a run of a visit whose claim it gave up ("A claim given up is made again"). It SHALL NOT report, end or move another claimer's run.

#### Scenario: Restart clears its own open run
- **GIVEN** card `<id>` is in `work` with run `r1` claimed through the API by `dispatcher`, and card `<c>` is in `work` with run `r1` claimed through the API by `dispatcher-2`
- **WHEN** the dispatcher is started and 5 seconds pass
- **THEN** `<id>`'s `r1` has `state` `"failed"`, `ended_by` `"dispatcher"` and a `note` that starts with `kaban-dispatcher: ` and contains `restarted`, and `<id>` is in `broken`
- **AND** `<c>`'s `r1` is still `claimed`, `<c>` is still in `work`, and `S` has not been started

#### Scenario: A board it does not serve is cleared too
- **GIVEN** `C` with `boards = ["build"]`, board `spare` was created with `W`, and a card on `spare` in `work` has run `r1` claimed through the API by `dispatcher`
- **WHEN** the dispatcher is started and 5 seconds pass
- **THEN** that run has `state` `"failed"` and `ended_by` `"dispatcher"`

### Requirement: A claim without an answer
When a claim meets passing trouble (no connection, no answer within `request_timeout`, a 5xx, or an answer that is not JSON), the dispatcher SHALL send the same claim once more after `retry_initial` seconds. A 409 `run-exists` to any claim, whose `run` has `claimed_by` its actor, `state` `claimed` and `started` `null`, SHALL be taken as its own claim, logged as `run.claimed` with `adopted` `true`.

#### Scenario: The claim's answer is lost
- **GIVEN** the dispatcher runs through a relay that forwards the first claim to the server and then closes the dispatcher's connection without passing on the answer, and passes every later request and answer, and `S` reports `done`
- **WHEN** card `<id>` is moved to `work` and 5 seconds pass
- **THEN** the relay has seen exactly two claim requests for `<id>`, the card has exactly one run, `r1`, with `state` `"done"`, `S` has been started exactly once, the card is in `review`, and the log has a `run.claimed` line for `<id>` with `adopted` `true`

### Requirement: A claim given up is made again
When a claim and its retry both meet passing trouble, the dispatcher SHALL give the claim up for that sweep, log one `claim.given-up` line at `warn` (`lane`, `lane_revision`) for that visit, and MAY claim the card again at a later sweep, with one attempt and its retry per sweep. Its own `claimed` run of that visit found meanwhile SHALL be adopted as in "A claim without an answer", not reported as lost.

#### Scenario: Two claims answered 503, the next sweep's claim succeeds
- **GIVEN** the dispatcher runs through a relay that answers the first two claim requests for `<id>` itself with 503, without passing them on, and passes every later request
- **WHEN** card `<id>` is moved to `work` and `sweep_interval` plus 3 seconds pass
- **THEN** the relay has seen exactly three claim requests for `<id>`, the card has exactly one run, `r1`, claimed by `dispatcher`, `S` has been started exactly once, and the log has exactly one `claim.given-up` line for `<id>`, with `lane_revision` 2, and a `run.claimed` line for `<id>` with `adopted` `false`

#### Scenario: A given-up claim the server did record is adopted
- **GIVEN** the dispatcher runs through a relay that passes the first two claim requests for `<id>` to the server but closes the dispatcher's connection without passing on either answer, and passes every later request and answer, and `S` reports `done`
- **WHEN** card `<id>` is moved to `work` and `sweep_interval` plus 3 seconds pass
- **THEN** the card has exactly one run, `r1`, with `state` `"done"`, no note that contains `lost track`, `S` has been started exactly once, the card is in `review`, and the log has one `claim.given-up` line and a `run.claimed` line for `<id>` with `adopted` `true`

### Requirement: A deleted board is dropped
On a `board.deleted` event for a board it serves, the dispatcher SHALL drop that board: no more sweeps of it and nothing more claimed on it, with one `board.dropped` line. It SHALL NOT count this as a lost stream or an error, and SHALL keep running.

#### Scenario: The owner deletes a served board
- **GIVEN** `C` with `boards = ["build"]`, the dispatcher runs through a relay that records every request, and a card on `build` is in `todo`
- **WHEN** the owner deletes `build`, and 6 seconds pass, covering at least two sweeps
- **THEN** within 2 seconds of the delete the log has exactly one `board.dropped` line with `board` `"build"`, and no `board.skipped`, `request.failed` or `stream.lost` line after it
- **AND** the relay has seen no request under `/api/v1/boards/build/` after the delete, exactly one stream request in all, and the dispatcher is still running

### Requirement: What a deleted board leaves behind
A run it still holds on a deleted board SHALL stop mattering: its command SHALL still be ended as "A run that ends while its command runs" (`harness-command`) states, no report and no outcome move SHALL be sent for it, its outcome SHALL get one `move.skipped` line with `reason` `board-deleted`, and its run folder SHALL be kept. A catch-up move not yet made SHALL be dropped.

#### Scenario: A command still ending when its board goes
- **GIVEN** `C` with `exit_grace = 3`, the dispatcher runs through a relay that records every request, and `S` reports `done` and then sleeps
- **WHEN** card `<id>` is moved to `work`, and once the run is `done` the owner deletes `build`
- **THEN** `S` receives `SIGTERM` between 3 and 5 seconds after the report, the relay has seen no move request for `<id>`, the log has a `move.skipped` line for it with `reason` `"board-deleted"`, its run folder still exists, and the dispatcher is still running

### Requirement: A board created again is a new board
A board created after a delete with the same key SHALL be served like any other board when the configuration serves it (all boards, or that key by name), from its first event or the next sweep, with nothing kept from the deleted board but the once-only log sets.

#### Scenario: The key used again
- **GIVEN** `C` with `boards = ["build"]`, the dispatcher is running, and the owner has deleted `build`
- **WHEN** the owner creates `build` again with `W` and moves a new card on it to `work`
- **THEN** within 3 seconds of the move that card has a run `r1` claimed by `dispatcher`, and `S` has been started for it

### Requirement: A named board that is missing
A board named in `boards` that the server does not list, at start or after a delete, SHALL NOT be a failure. The dispatcher SHALL log one `board.skipped` line with `reason` `board-missing` for each time the board is found missing, unless that absence began with its `board.dropped` line, and SHALL serve the board once it exists.

#### Scenario: Named but not there yet
- **GIVEN** `C` with `boards = ["build", "later"]` and no board `later` on the server
- **WHEN** the dispatcher is started, 6 seconds pass, and then the owner creates `later` with `W` and moves a card on it to `work`
- **THEN** after the 6 seconds the dispatcher is still running and the log has exactly one `board.skipped` line with `board` `"later"` and `reason` `"board-missing"`
- **AND** within 3 seconds of the move the card has a run claimed by `dispatcher`

### Requirement: A board or card gone under a request
A 404 answer to a claim, a read or a move about a board or card the dispatcher was about to act on SHALL be logged once (`claim.refused` or `move.refused` with `status` 404, or `board.skipped` with `board-missing` for a board read in a sweep) and dropped, and SHALL NOT be retried or end the program.

#### Scenario: The board goes before the claim arrives
- **GIVEN** `C` with `request_timeout = 5`, and the dispatcher runs through a relay that holds every claim request for 2 seconds before passing it on
- **WHEN** card `<id>` is moved to `work`, and while its claim is held the owner deletes `build`
- **THEN** the log has exactly one `claim.refused` line for `<id>` with `status` 404, `S` has not been started, the relay has seen exactly one claim request, and the dispatcher is still running

#### Scenario: The board goes before the move arrives
- **GIVEN** `C` with `request_timeout = 5`, the dispatcher runs through a relay that holds every move request for 2 seconds before passing it on, and `S` reports `done`
- **WHEN** card `<id>` is moved to `work`, and while the outcome move is held the owner deletes `build`
- **THEN** the log has exactly one `move.refused` line for `<id>` with `status` 404, the relay has seen exactly one move request, and the dispatcher is still running
