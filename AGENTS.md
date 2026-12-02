# AGENTS.md

Instructions for AI coding agents working in this repo.

- No code, assets or text from any earlier implementation of Kaban, or of a Kaban dispatcher, may be used.
- Public repository on `github.com/databeets`. Commit and push only when the owner asks.
- Contract truth for Kaban lives in `kaban`'s OpenAPI snapshots and test suites, and dispatcher behavior is verified by this repo's `tests/` suite (`uv run pytest`, `mypy`, `ruff`). OpenSpec is not required for every change; use it only when explicitly requested for larger changes.
- The Kaban server is a separate project and this program is only a client of its HTTP API and event stream. It never reads or writes the server's data files. Do not depend on anything about the server beyond its documented HTTP API and SSE event contract; never change the server from here.
- The dispatcher has no model inside. It never decides whether work is good; it starts what its configuration names and acts on the outcome an agent reports.
- The stack is Python managed with `uv`. Keep the configuration file, the command line, the environment given to a started command, the log format and the exit statuses free of anything Python-specific: a later rewrite in another language must be able to pass the same checks.
- Secrets stay out of the repo, the log and the board: tokens are read from files named in the configuration, never committed, never printed.
- Nothing personal or employer-related goes into the repo: no names, addresses, account ids, host names or absolute local paths.
- No third-party dependencies unless the change's design justifies one.
- OpenSpec telemetry stays off. Run `openspec` with `DO_NOT_TRACK=1 OPENSPEC_TELEMETRY=0 OPENSPEC_NO_UPDATE_CHECK=1` set.
