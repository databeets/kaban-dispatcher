# Kaban dispatcher

`kaban-dispatcher` is an optional program that runs beside a Kaban server, the kanban board that is the system of record for a personal "AI factory". Each Kaban board has a workflow, and some of its lanes are of kind `agent`: entering one means an agent should work the card. Kaban itself stays passive. It owns the state and the rules, emits events, never starts an agent and holds no agent credentials. The dispatcher is the part that acts:

- it listens to the server's event stream, with a periodic sweep as a backup;
- when a card enters an `agent` lane whose runner profile it serves, it claims a run for the card;
- it finds the lane's skill (prose instructions) and the runner profile (what to start, where, for how long, with which credentials) in its own configuration, and starts the harness command for it;
- the agent writes its results onto the card and reports an outcome (`done`, `needs-input` or `failed`) through Kaban;
- the dispatcher then makes the move the board's workflow names for that outcome.

It has no model inside. Any AI orchestration happens inside one lane, within the harness the dispatcher starts. Several dispatchers can run side by side, each serving its own runner profiles, on one machine or several; the server's claim rule makes sure a card is taken once.

Status: planned, nothing built (2026-11-28). The first change is in `openspec/changes/`.

## What it needs from the Kaban server

The Kaban server is a separate project. This program is only a client of its HTTP API and event stream, as specified in that project's OpenSpec changes: board workflows (lane kinds, `skill`, `runner`, actor kinds, `outcomes`), runs (claim, report, the card's run of its current visit, `run.changed` events), actor identity (tokens and `whoami`), comments and the stream ping. It never reads or writes the server's data files.

## Building

Not possible yet: nothing is built. The planned stack is Python managed with `uv`; see the change's `design.md`.

## How work is done here

- Requirements live as OpenSpec changes in `openspec/`. A change is approved before any code is written.
- Acceptance checks are written from the scenarios, kept apart from the implementation, before it is built.

## Setup

- Install the OpenSpec CLI, for example with Homebrew: `brew install openspec`.
- Turn off its usage telemetry before first use: `openspec config set telemetry.enabled false`, or set `OPENSPEC_TELEMETRY=0` (and `DO_NOT_TRACK=1`) when running it.

## Licence

Not chosen yet. Not released.
