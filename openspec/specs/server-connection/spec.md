# server-connection Specification

## Purpose

Keeps the dispatcher working through trouble with the Kaban server: one event stream, judged dead after a stated silence, reconnected with growing delays and followed by a sweep; requests with time limits; failed reports retried; commands left running while the server is away; and a refused token ending the program cleanly. The server, board `build`, workflow `W`, `F`, `C`, `S`, the relay, the log and "card `<id>` in `work`" are as defined in the `run-dispatch` spec.

## Requirements

### Requirement: HTTP API only
The dispatcher SHALL learn and change the boards' state only through HTTP requests under `/api/v1` at `server.url`, and SHALL NOT read or write the server's data directory.

#### Scenario: Everything goes through the API
- **GIVEN** the dispatcher runs through a relay that records every request, and `S` reports `done`
- **WHEN** card `<id>` is moved to `work` and 5 seconds pass
- **THEN** the card is in `review`, and every request the relay recorded from the dispatcher has a path that starts with `/api/v1/`

### Requirement: One event stream
While it runs, the dispatcher SHALL keep exactly one connection to `GET /api/v1/events/stream`, without a board filter, and SHALL ignore events of boards it does not serve. Messages it does not act on, such as `stream.ping` and `card.commented`, SHALL be ignored without a log line.

#### Scenario: One stream connection
- **GIVEN** `C` with `boards = ["build"]`, a second board `spare` exists, and the dispatcher runs through a relay that records every request
- **WHEN** 5 seconds pass
- **THEN** the relay has seen exactly one open request to `/api/v1/events/stream`, with no query

#### Scenario: A comment is ignored silently
- **GIVEN** the dispatcher is running and a card `<c>` on `build` is in `todo`
- **WHEN** the owner adds a comment to `<c>` and 3 seconds pass
- **THEN** no line of the log has `card` `"<c>"`, and the card has no runs

### Requirement: Token on writes only
With a token file named, the dispatcher SHALL send `Authorization: Bearer <token>` on every `POST` it makes and on `GET /api/v1/whoami`, and SHALL send no `Authorization` header on any other `GET`, the event stream included.

#### Scenario: Header on the claim, none on reads
- **GIVEN** the server runs with identity on, `C` names `server.token_file` holding the dispatcher's token `<D>`, and the dispatcher runs through a relay that records every request
- **WHEN** card `<id>` is moved to `work` and 3 seconds pass
- **THEN** the claim request has the header `Authorization` exactly `Bearer <D>`, the `GET /api/v1/whoami` request has the same header, and no other `GET` request the relay recorded has an `Authorization` header

### Requirement: A silent stream is dead
The dispatcher SHALL count the stream as lost when it closes, fails, or brings no bytes at all (no event, ping or comment) for `stream_silence` seconds, log one `stream.lost` line with `reason` `closed`, `error` or `silent`, and reconnect.

#### Scenario: Silence
- **GIVEN** `C` with `stream_silence = 2`, and the dispatcher runs through a relay that, after the first 3 seconds, keeps the stream connection open but passes nothing more on it
- **WHEN** 8 seconds pass
- **THEN** the log has a `stream.lost` line with `reason` `"silent"`, and the relay has seen a second request to `/api/v1/events/stream` within `stream_silence` plus 2 seconds of the last bytes it passed on

#### Scenario: Pings keep a quiet stream alive
- **GIVEN** `C` with `stream_silence = 8`, and nothing changes on the server
- **WHEN** the dispatcher runs for 25 seconds
- **THEN** the log has exactly one `stream.connected` line and no `stream.lost` line

### Requirement: Reconnect delays
After a failed attempt, the dispatcher SHALL wait before the next: `retry_initial` seconds the first time, then twice the previous wait, at most `retry_max`. A successful connection SHALL reset the delay. It SHALL keep trying for as long as it runs.

#### Scenario: Delays grow and stop growing
- **GIVEN** `C` with `retry_initial = 0.5` and `retry_max = 2`, the dispatcher is running through a relay, and the relay then closes the stream and refuses every new stream request for 10 seconds
- **WHEN** those 10 seconds pass
- **THEN** the relay has seen between 4 and 8 stream requests in them, no two less than 0.4 seconds apart and none more than 2 plus `request_timeout` seconds after the one before

### Requirement: A sweep after each reconnect
After every reconnect of the stream, the dispatcher SHALL sweep, so that cards moved while it was not connected are found.

#### Scenario: A card moved while the stream was down
- **GIVEN** `C` with `sweep_interval = 600`, the dispatcher runs through a relay, and the relay closes the stream and refuses new stream requests for 3 seconds while passing every other request
- **WHEN** card `<id>` is moved to `work` during those 3 seconds, directly on the server
- **THEN** within 3 seconds after the relay lets the stream reconnect, the card has a run claimed by `dispatcher`, and the log has a `sweep.started` line with `trigger` `"reconnect"`

### Requirement: Request time limit
A request other than the event stream SHALL count as failed when its whole answer has not arrived within `request_timeout` seconds.

#### Scenario: A slow answer
- **GIVEN** `C` with `request_timeout = 1`, and the dispatcher runs through a relay that holds every answer to `GET /api/v1/boards/build/cards` for 3 seconds
- **WHEN** a sweep runs
- **THEN** within 2 seconds of the sweep's request the log has a `request.failed` line for it with `status` `null`, and the dispatcher keeps running

### Requirement: What counts as passing trouble
No connection, no answer within the time limit, a 5xx answer (a 503 from `GET /api/v1/whoami` while the server's tokens file is unusable included), a 408 or 429 answer, and an answer that is not JSON SHALL count as passing trouble. Each failed request SHALL be logged once as `request.failed`, with the answer's status or `null`.

#### Scenario: A server error is logged and lived through
- **GIVEN** the dispatcher runs through a relay that answers the next request to `GET /api/v1/boards/build/workflow` with 503
- **WHEN** a sweep runs, and the next one runs
- **THEN** the log has a `request.failed` line with `status` 503, and the dispatcher is still running after the next sweep

### Requirement: A refused read
A read answered 404 SHALL keep the meanings of "A board or card gone under a request" (`run-dispatch`). Any other refusal of a read, 401 apart (such as 400, 403 or 409), SHALL be logged as one `request.failed` line and not retried within that step: a sweep goes on with the next card or board, with no `board.skipped` or `board.dropped` line, and the next sweep reads afresh.

#### Scenario: A refused workflow read is logged and the board kept
- **GIVEN** `C` with `boards = ["build"]`, and the dispatcher runs through a relay that answers the first two requests to `GET /api/v1/boards/build/workflow` itself with 403 and `{"error": "not allowed"}`
- **WHEN** card `<id>` is moved to `work` and `sweep_interval` plus 3 seconds pass
- **THEN** the log has a `request.failed` line with `path` `"/api/v1/boards/build/workflow"` and `status` 403, no `board.skipped` and no `board.dropped` line, and the card has a run claimed by `dispatcher`

### Requirement: A refused read in a held run
When a read a held run's step needs is refused as "A refused read" states, the dispatcher SHALL end the run as for an internal error: the command, if running, ended as on a stop, and the run, if still open, reported `failed` with a note that contains `refused a read` and the status.

#### Scenario: The card read after the claim is refused
- **GIVEN** the dispatcher runs through a relay that answers every `GET /api/v1/boards/build/cards/<id>` itself with 403 and `{"error": "not allowed"}`, and passes every other request
- **WHEN** card `<id>` is moved to `work` and `sweep_interval` plus 3 seconds pass
- **THEN** the card has exactly one run, with `state` `"failed"`, `started` `null` and a `note` that contains `refused a read` and `403`, `S` has not been started, and the card is in `broken`

### Requirement: Failed reports are retried
A `running` or `failed` report, and the read of a run after its command ended, that meet passing trouble SHALL be tried again after the delays of "Reconnect delays", until answered, while the dispatcher runs or until its stop deadline. A sweep that meets passing trouble SHALL end and wait for the next.

#### Scenario: The server is away when the command fails
- **GIVEN** the dispatcher is running, `S` waits until the server no longer answers and then exits 3, and card `<id>` was moved to `work`
- **WHEN** the checker stops the server, waits 4 seconds after `S`'s exit, and starts the server again on the same port and data directory
- **THEN** within `retry_max` plus 3 seconds of the server's new start the run has `state` `"failed"` with a `note` that contains `exit status 3`, and the card is in `broken`

### Requirement: Commands outlive passing trouble
Passing trouble with the server SHALL NOT end, signal or hold up a running command.

#### Scenario: The server stops during a run
- **GIVEN** the dispatcher is running, `S` sleeps, and card `<id>` was moved to `work` and its run is `running`
- **WHEN** the server is stopped for 5 seconds and then started again
- **THEN** `S` has received no signal, and after the server's new start the run is still `running`

### Requirement: Refusals are not retried
A claim, report or move answered with a 4xx status other than 401 SHALL NOT be sent again, and SHALL be handled as the `run-dispatch` and `run-outcomes` specs state for that request.

#### Scenario: A refused claim is sent once
- **GIVEN** the dispatcher runs through a relay that records every request and answers every claim itself, without passing it on, with 409 and `{"error": "not in an agent lane", "reason": "not-agent-lane"}`
- **WHEN** card `<id>` is moved to `work` and 6 seconds pass, covering at least two sweeps
- **THEN** the relay has seen exactly one claim request for `<id>`, the card has no runs, and the dispatcher is still running

### Requirement: A refused token ends the program
An answer of 401 to any request SHALL make the dispatcher log one `token.refused` line, stop as on a stop signal, and exit with status 5.

#### Scenario: The token is removed while running
- **GIVEN** the server runs with identity on, the dispatcher runs with its token and `max_parallel = 2` in `stand-in`, `S` sleeps, and card `<id>` was moved to `work` and its run is `running`
- **WHEN** the owner removes the dispatcher's token with `kaban-server token remove`, and card `<id2>` is then moved to `work` by the owner
- **THEN** the dispatcher exits with status 5 within `stop_timeout` seconds, `S` has been ended, `<id2>` has no runs, and the log has a `token.refused` line
