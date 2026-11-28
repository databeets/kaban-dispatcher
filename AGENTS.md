# AGENTS.md

Instructions for AI coding agents working in this repo.

- No code, assets or text from any earlier implementation of Kaban, or of a Kaban dispatcher, may be used.
- This repo is local only. Never add a remote, push, or create a GitHub repo. Commit only when the owner asks.
- Specs first: an OpenSpec change with scenarios is approved before any code is written.
- Checks are written from the scenarios before the implementation, and kept outside this repo, in the checks repository `kaban-checks`. Whoever implements does not see or edit the checks.
- The Kaban server is a separate project and this program is only a client of its HTTP API and event stream. It never reads or writes the server's data files. Do not depend on anything about the server beyond its specs; never change the server from here.
- The dispatcher has no model inside. It never decides whether work is good; it starts what its configuration names and acts on the outcome an agent reports.
- The stack is Python managed with `uv`. Keep the configuration file, the command line, the environment given to a started command, the log format and the exit statuses free of anything Python-specific: a later rewrite in another language must be able to pass the same checks.
- Secrets stay out of the repo, the log and the board: tokens are read from files named in the configuration, never committed, never printed.
- Nothing personal or employer-related goes into the repo: no names, addresses, account ids, host names or absolute local paths. The repo may become public.
- No third-party dependencies unless the change's design justifies one.
- OpenSpec telemetry stays off. Run `openspec` with `DO_NOT_TRACK=1 OPENSPEC_TELEMETRY=0 OPENSPEC_NO_UPDATE_CHECK=1` set.
