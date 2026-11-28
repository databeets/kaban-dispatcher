# Proposal

## Why

Kaban now has workflows with `agent` lanes, and runs: a record of one agent attempt on a card, claimed by a dispatcher, reported by the agent, ended with an outcome, with the workflow naming the lane a card goes to for each outcome. Kaban itself stays passive by design. It never starts an agent, holds no agent credentials and never moves a card for an outcome. So nothing yet does the work between lanes: a card moved into an `agent` lane sits there until a person starts an agent by hand, and after the agent reports, a person makes the move.

This change adds that missing piece as a separate, optional program, `kaban-dispatcher`. It has no model inside. It is a client of Kaban's HTTP API and event stream, like the Mac app and the command-line client.

The change is done when, from outside the program, with a Kaban server whose board has an `agent` lane naming a runner profile the dispatcher serves:

- a card moved into that lane is claimed once, the profile's command is started with what an agent needs, and after the agent reports `done` the card is moved to the lane the workflow names;
- `needs-input` and `failed` go where the workflow names, and nowhere when it names nothing;
- a command that dies, or hangs past its time limit, ends as a `failed` run with a note saying why;
- two dispatchers serving the same profile start the command for a card once;
- a dispatcher started after cards were moved finds them;
- stopping and restarting the dispatcher leave no run open and no command running.

## What Changes

- **A new program, `kaban-dispatcher`,** in this new repository, run in the foreground with one configuration file: `kaban-dispatcher [--config <file>] [--check]`, with fixed exit statuses.
- **Configuration** (one TOML file): the server's address, the dispatcher's actor name, a file holding its token, which boards it serves, where it keeps run folders, where skills live, limits, every timing, and one or more **runner profiles**. A profile names the command line to start (an argument list with a small set of placeholders, never passed through a shell), its working directory, its time limit, how many of its runs may be in progress at once, extra environment, an output size limit, and the reporter actor with a file holding the reporter's token. Every key has a stated default or is required; any error stops the start before anything is claimed.
- **What it serves:** the boards named in its configuration, or all, and only lanes of kind `agent` whose `runner` names one of its profiles. Everything else it ignores, so several dispatchers can run side by side. The server's claim rule guarantees a card is taken once, and a refused claim is not an error.
- **When it acts:** on a `card.moved` event into a served lane, and on a sweep at start-up, after every reconnect of the stream, on a fixed interval, and when a run slot frees. It never claims a card that already has a run at its current `lane_revision`, whatever that run's outcome: there is no automatic retry. It does not claim blocked cards, and picks them up once they are no longer blocked.
- **Skills** are files of prose in the dispatcher's skills folder, found by the lane's `skill` name. A lane with no skill runs with an empty skill file; a named skill with no file is not claimed, and the log says so.
- **One harness adapter, a command.** The dispatcher claims, writes a run folder (the run, the card, the skill), starts the command in its own process group with the server's address, board, card, run, reporter actor and token, skill and budget in its environment, under the names the command-line client already reads, marks the run running, and keeps the command's output in a file per run, capped in size. The adapter boundary is designed for more adapters later; this change builds one.
- **Outcomes:** the agent reports its own outcome through Kaban with the reporter's token. If the command ends without the run having an outcome, or runs past its time limit (then it is ended: a polite signal, a grace period, then a kill of its process group), the dispatcher reports `failed` with a short note saying why. Once a run has an outcome, the dispatcher makes the move the workflow's `outcomes` name; with no move named it leaves the card and says so in its log; a move the server refuses is logged.
- **Stopping and restarting:** on a stop signal it claims nothing new, ends its commands, reports their runs `failed` (the dispatcher stopped) and exits within a stated time. Its own open runs that it does not hold, found at start-up or later, are reported `failed` (the dispatcher restarted, or lost track of the run). It never touches another claimer's runs.
- **Deleted boards:** on `board.deleted` for a board it serves, the dispatcher drops it with one log line and carries on; a command still ending on it is ended as usual, and its outcome move is dropped. A board created again with the key is served like any new board, and a named board that does not exist is noted once, not an error.
- **Trouble with the server:** request time limits, retry delays that double up to a cap, reconnecting the stream with a sweep after each reconnect, `stream.ping` to tell a quiet stream from a dead one, and a refused token ending the program with its own status after its commands are ended.
- **Secrets:** tokens come only from files named in the configuration, are given to a command only through its environment, and never appear in the log, in notes, in a run folder or in error output.
- **Its own record:** a log of one JSON object per line on standard error (and optionally a file), one line per thing it did or decided not to do, with the board, card and run.
- **`--check`** validates the configuration and what the dispatcher can see of the server (boards, lanes, skills, whether its actor counts as a dispatcher, whether its token is accepted), writes nothing to the board, and exits.
- **No judge.** An older planning card spoke of "a judge step" that picks the runner and decides whether a job is done. The owner's newer brief replaces it: the runner comes from the lane's `runner` name and the dispatcher's own configuration, and "done" is what the agent reports. There is no judge and no model in the dispatcher.

## Capabilities

### New Capabilities

- `dispatcher-command`: how the program is run, its options, `--help`, `--version`, `--check`, the start sequence, stopping on a signal, and the exit statuses.
- `dispatcher-config`: the configuration file, every key, defaults, paths, validation, tokens read from files, and the errors that stop the start.
- `run-dispatch`: which boards and lanes it serves, when it looks for cards (events and sweeps), which cards it claims and which it skips, the claim and the refusals it gets, limits on runs in progress, skills, and its own open runs that it does not hold.
- `harness-command`: the command adapter: starting the command, placeholders, the environment and the run folder given to it, its output file, its time limit and how a command is ended.
- `run-outcomes`: the `failed` reports the dispatcher makes and their notes, and the move it makes for each outcome.
- `server-connection`: the event stream, pings and silence, reconnecting, request time limits, retries and their delays, server errors and a refused token.
- `dispatcher-log`: the log's format, its events and their keys, and keeping tokens out of it.

### Modified Capabilities

None. This is a new repository with no standing specs.

## Order with the Kaban changes

This program is specified against the Kaban server's specs as they will stand once these changes are built and archived, all before the dispatcher is built: `add-board-workflows` (lane kinds, `skill`, `runner`, actor kinds, `workflow.replaced`), `add-actor-identity` (tokens, `Authorization: Bearer`, the client's `KABAN_TOKEN`), `add-card-comments`, `add-runs` (claims, reports, `run.changed`, `outcomes`, the client's `run` commands) `add-stream-ping` (`stream.ping` every 5 seconds) and `add-board-delete` (an owner deletes a board whole; refused while any of its runs is `claimed` or `running`; one `board.deleted` event; 404 for the board afterwards; the key free again at once). None of them is edited here.

`add-runs` is being amended for the dispatcher, and this change is written against the amended contract:

- **One run per visit to a lane:** a claim for a card that already has a run at its current `lane_revision`, whatever its state, is refused with 409 `run-exists`, and the body carries that run's summary. `open-run` and `outcome-reported` are gone.
- **The card's `run` is the run of its current visit,** open or ended, as `id`, `state`, `runner`, `claimed_by`, `claimed`, `started`, `ended`, or `null`.
- **A move may name `lane_revision`,** and is refused with 409 when it is not the card's.
- **`GET /api/v1/whoami`** says whether identity is on and whose token was sent.

What that removed from this change: the read of a card's runs before each claim (candidates are cards whose `run` is `null`, from the card lists); the extra read after a claim without an answer (the retry's `run-exists` carries the run); the per-board open-runs reads (lost runs and catch-up moves read `run` from the card lists); the card read and the three-try loop of an outcome move (it names `lane_revision` and is sent once); and the token probe with its dependence on the server's order of checks (`--check` now sends no write).

**Known and accepted** in the Kaban contract, designed around here: two dispatchers must not share an actor name; `blocked` is not on the card, so the dispatcher computes it and the server's refusal is the final word; lane `skill` names may be any text, so unsafe ones are refused here; the default workflow lets any actor kind make any move, so "an agent never moves its own card" holds only where a workflow's transitions say so; the stream has no replay, so a sweep follows every reconnect. If any is amended before the dispatcher is built, the builder re-reads it first (task 1.1).

## Impact

- **New repository** `kaban-dispatcher`: a `uv` project with its own `pyproject.toml`, `uv.lock` and `.python-version` (3.14, like the Kaban projects), the program, its tests with a stand-in server and stand-in commands of its own, and a `README.md` section on configuration, running and the log.
- **Kaban server and client:** no change. The dispatcher uses only their specified API, stream and client settings.
- **The owner's boards:** nothing happens until a board's workflow names a `runner` on an `agent` lane, lists the dispatcher's actor among its dispatchers, names `outcomes`, and a dispatcher serving that profile runs. The default workflow names no runner, so a dispatcher ignores boards that use it.
- **For the verifier** (the checks repository, not edited by this change): new black-box checks that run `kaban-dispatcher` against a real Kaban server and a stand-in command of the checker's own; the program is run as `uv run --project <repository> kaban-dispatcher` by default.
- **Not in this change, each later:**
  - a judge, or any model in the dispatcher;
  - automatic retries and any scheduling policy beyond oldest card first;
  - budgets enforced against `ai_budget_usd` (the budget is only passed on);
  - sandboxes and the set-up of remote machines;
  - more harness adapters;
  - parallel attempts in one lane;
  - watchers for `waiting` lanes;
  - running as a background service;
  - real agent runs: one example profile for a coding agent run headless is documented and marked untested;
  - cleaning up old run folders.

## Remaining assumptions

The owner reviews this change once, at the end. Everything below was settled without asking him. Items 1 to 13 were decided by the orchestrator in his place; items 14 onward by the planner. Each says why.

1. **Orchestrator: no model inside, and no judge.** The runner comes from the lane's `runner` name and the dispatcher's configuration; "done" is what the agent reports. Reason: the owner's brief is newer than the card that spoke of a judge, and replaces it.
2. **Orchestrator: stack.** Python with `uv`, the Kaban server's quality gates (`ruff format --check`, `ruff check`, `mypy`, `pytest`), one program `kaban-dispatcher` run in the foreground with one configuration file. Requirements stay language-neutral. No service installation in this change.
3. **Orchestrator: a client of the HTTP API only.** It never touches Kaban's data files. It acts as one actor, named in its configuration, of kind `dispatcher` in the boards' workflows, with its token when identity is on.
4. **Orchestrator: what it serves.** The boards named in its configuration (or all), and only lanes whose `runner` names a profile it is configured for. Anything else it ignores; a refused claim is not an error.
5. **Orchestrator: when it acts.** On a card entering an `agent` lane, and on a sweep at start-up, after every reconnect and on a fixed interval. It never claims a card that already has a run at its current `lane_revision`, whatever that run's outcome; no automatic retry. It does not claim blocked cards and picks them up when they are no longer blocked.
6. **Orchestrator: one harness adapter, a command,** with an argument list and a small set of placeholders, never through a shell; a working directory, a time limit, a limit on parallel runs, and the reporter actor with its token. The command gets what an agent needs under the names the command-line client reads. An adapter boundary, one adapter. One example profile for a real harness in the documentation, marked untested.
7. **Orchestrator: skills** are files of prose in the dispatcher's configuration folder, found by the lane's `skill` name; no skill, or no file, is a stated case.
8. **Orchestrator: the outcome** is reported by the agent. When the command ends without an outcome, or runs past its time limit (then: polite signal, grace, kill, children included), the dispatcher reports `failed` with a short note. With an outcome, it makes the workflow's move; no move named means the card stays and the log says so; a refused move is logged and nothing more.
9. **Orchestrator: stopping and restarting.** On a stop signal: claim nothing new, end running commands, report those runs `failed` (dispatcher stopped), exit with a stated status within a stated time. At start: report its own open runs `failed` (dispatcher restarted). Never touch another claimer's runs.
10. **Orchestrator: trouble with the server:** stated retries with stated limits, no busy loop, no crash that leaves commands running unreported; `stream.ping` tells a quiet stream from a dead one.
11. **Orchestrator: secrets.** Tokens come from files named in the configuration, reach a command only through its environment, and never appear in the log, notes or error output.
12. **Orchestrator: its own record.** A log a person and a program can read, one line per thing done or not done, with board, card and run; each command's output in a capped file per run, never on the card.
13. **Orchestrator: configuration errors** stop the start with a clear message and a stated exit status before anything is claimed; `--check` validates the configuration and what it can see of the server, then exits.
14. **Seven capabilities** (command, configuration, dispatch, harness command, outcomes, server connection, log). Reason: each is a behaviour a verifier checks on its own, and the adapter (`harness-command`) is the part a later adapter change replaces.
15. **The configuration is one TOML file.** Reason: a standard format with comments, typed numbers and lists, readable in every language, with no extra dependency in the chosen stack. YAML was rejected for its implicit typing, JSON for having no comments.
16. **Relative paths in the configuration are taken from the configuration file's folder,** and the default file is `kaban-dispatcher.toml` in the working directory. Reason: a configuration folder moves as a whole (skills, token files, state), whatever the working directory.
17. **The log is JSON Lines on standard error** (and appended to `log_file` when set), each line with the keys `at`, `level`, `event`, `board`, `card`, `run` and `message`, plus stated keys per event. Reason: one line per decision that a program parses without a custom grammar and a person can still read; `message` is the human sentence.
18. **Standard output carries only `--help` and `--version`.** `--check` reports through the log like everything else. Reason: one place for everything the program says.
19. **Exit statuses 0 to 6:** 0 clean stop or clean check; 1 stopped with a run left unreported, or an internal error; 2 usage; 3 configuration (including a token of another actor); 4 server not reached at start; 5 token refused; 6 `--check` found a problem on the server's side. Reason: each is a different thing for a person or a supervisor to fix.
20. **`boards` left out means every board on the server,** picked up as boards are created. Reason: the brief's "or all", and lanes are still filtered by runner, so an unused board costs nothing.
21. **Each profile must name a `reporter` different from the dispatcher's actor;** its token file is optional (needed only with identity on). Reason: an agent must never hold the dispatcher's identity, and with identity off no token exists.
22. **A command's environment** is the dispatcher's own, without any variable whose name starts with `KABAN_`, plus the profile's `env`, plus the dispatcher's `KABAN_` settings. Reason: harnesses need `PATH` and `HOME`, and the client refuses to run when both `KABAN_TOKEN` and `KABAN_TOKEN_FILE` are set, so an inherited token setting must not leak in.
23. **Each run gets a folder** `<state_dir>/runs/<board>/<card>/<run>-<claim time>/` holding `run.json`, `card.json`, `skill.md` and `output.log`, private to the user, kept after the run, never cleaned up in this change. Reason: the command needs files it can read, a person needs the output afterwards, and the claim time keeps folders apart after a data reset reuses run ids.
24. **Placeholders** are `{board}`, `{card}`, `{run}`, `{lane}`, `{run_dir}` and `{skill_file}`, with `{{` and `}}` for literal braces; any other brace is a configuration error. Reason: everything else is in the environment and the run folder; a short list is easy to check.
25. **A skill is the file `<skills_dir>/<skill>.md`.** A skill name that is not a safe file name (letters, digits, `.`, `_`, `-`, not starting with `.`, no `..`) counts as missing. A missing skill is not claimed (`skill-missing` in the log) and is picked up once the file exists; a lane with no skill runs with an empty `skill.md`. Reason: claiming and then failing would use up the lane visit for a configuration slip, and a lane name must never reach outside the skills folder.
26. **When a run ends while its command still runs** (the agent reported, the owner ended it, the card was moved away), the command gets `exit_grace` seconds (default 30) to exit by itself, and is then ended like a command past its time limit. Reason: an agent that reports and then exits must not be killed, and one working on a card that moved away must not run on until its time limit.
27. **The dispatcher's own open runs that it does not hold** are reported `failed` at every sweep, not only at start-up, on every board the server lists, found as the cards' `run`. Reason: the same rule covers a restart and a claim whose answer was lost; it only ever touches runs whose `claimed_by` is its own actor.
28. **A claim without an answer** (time-out, lost connection, 5xx) is sent once more. A 409 `run-exists` whose run has `claimed_by` its actor and `state` `claimed` is taken as its claim. Reason: a lost answer must neither start a second attempt nor waste the first.
29. **Outcomes reported while no dispatcher was watching are caught up:** a sweep that finds a card still in a served lane whose `run` was claimed by its actor and has ended makes that outcome's move. Reason: a crash between an agent's `done` and the dispatcher's move would otherwise leave the card stuck forever, since it is never claimed again.
30. **An outcome move is made from a fresh read of the workflow,** names the run's `lane_revision`, and is sent once; a 409 means the card left that visit and is logged as `card-elsewhere`. Reason: an edit between the report and the move must not lose the move, while a card a person moved elsewhere must be left alone.
31. **The token is checked at start-up with `GET /api/v1/whoami`:** 401 exits with status 5; a token of another actor is a configuration error (status 3) whose message names both actors; with identity off there is nothing to check. Reason: a wrong token should stop the start, not the first claim.
32. **A 401 at any time stops the dispatcher** as a stop signal would, with exit status 5. Reason: without an accepted token it can neither claim nor report, and running on would only fill the log.
33. **Blocked is computed by the dispatcher** from `depends_on` and the dependencies' lane kinds, with a sweep of a board when one of its cards enters a `done` lane and a check of a card whose `depends_on` is edited. The server's `blocked` refusal remains the guard, and a claim refused as `blocked` may be sent again at a later sweep. Reason: the card list does not say whether a card is blocked.
34. **Each dispatcher needs its own actor name.** Two dispatchers sharing one would each report the other's runs `failed` as their own lost runs. Reason: a run records only `claimed_by`; nothing else tells two dispatchers apart.
35. **A decision not to act is logged once** per card, lane revision and reason in the program's life. Reason: sweeps repeat every interval, and the log must stay readable.
36. **Default timings:** sweep 30 s, stream silence 15 s, request time limit 10 s, retry delays from 1 s doubling to 30 s, start-up 30 s, kill grace 10 s, exit grace 30 s, stop 30 s; profile time limit 3,600 s. All accept decimals so that checks can use fractions of a second. Reason: values that suit a person's machine; settings for checks.
37. **Limits:** `max_runs` 4 in all (1 to 64), `max_parallel` 1 per profile (1 to 64), output file 1 MiB per run (1 KiB to 1 GiB). Reason: small, safe defaults on one machine.
38. **The output file is not filtered for tokens.** It is the command's own output, kept in a folder only the user can read, and never written onto the card or into the log. Reason: filtering a byte stream is fragile, and the dispatcher never copies the file anywhere.
39. **Candidates are taken in board key order, then card number,** oldest first. Reason: deterministic, and the same order as Kaban's card list.
40. **A profile's program is looked up at start-up** (on `PATH` unless it contains `/`); not found is a configuration error. Reason: a typo is found before a card is claimed.
41. **`--check` sends no write at all;** only reads, including the identity request of item 31. It does not create the state folder.
42. **A token-shaped text anywhere in the configuration** is a configuration error that names the key and never the value. Reason: it enforces "tokens only from files".
43. **A run the dispatcher reports `failed`, on stop or at restart too, gets the `failed` move** the workflow names. Reason: the same rule for every outcome.
44. **Every note the dispatcher writes starts with `kaban-dispatcher: `** and names the cause in a stated phrase. Reason: a person reading the card sees who wrote it; a check can match the phrase.
45. **The dispatcher never reports a cost.** Reason: it does not know one; the agent reports its own.
46. **No runtime dependency beyond the standard library** (design, decision 9).
47. **A deleted board is dropped, not mourned:** one `board.dropped` line, no more requests about it, no reconnect (the stream is never filtered, so it does not end), no exit. Reason: deleting a board is the owner's ordinary act, and the server's 404s afterwards are expected.
48. **A run still held on a deleted board** (it can only have ended, since the server refuses the delete while a run is open) has its command ended as usual, sends no report or move, and logs `move.skipped` `board-deleted`; a pending catch-up move is dropped. Reason: nothing is left running, and there is no card left to move.
49. **A named board that does not exist** is a `check.note` (`board-missing`, exit 0) in `--check`, and one `board.skipped` line per absence while running, none after a `board.dropped` line; it is served once it exists. Reason: boards come and go, and a configuration naming a board ahead of time is not wrong.
50. **A 404 for a board or card about to be acted on** is logged once (`claim.refused`, `move.refused` with status 404, or `board.skipped` `board-missing`) and dropped. Reason: it is a delete that raced the request, the same as any other refusal.
