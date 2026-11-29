# dispatcher-config Specification

## Purpose

Defines the dispatcher's one configuration file: every key with its type, default and limits, how paths and token files are read, and the errors that stop the start before anything is sent to the server. The server, `F`, `C`, `S` and the log are as defined in the `run-dispatch` spec. "A stand-in server" is a small HTTP server of the checker's on a free port `Q` that records every request it receives; "`C` pointed at `Q`" is `C` with `url = "http://127.0.0.1:Q"`. "Refused as a configuration error" means: the exit status is 3 within 2 seconds, standard output is empty, standard error holds one `config.invalid` line whose `message` names the stated key path, and nothing was claimed or sent.

## Requirements

### Requirement: One configuration file
The configuration SHALL be one file in TOML version 1.0, named by `--config`, or else `kaban-dispatcher.toml` in the working directory. It SHALL be read once, at start-up. Changes to it SHALL take effect only at the next start.

#### Scenario: The default file name
- **GIVEN** `C` is copied to `F/kaban-dispatcher.toml`
- **WHEN** `kaban-dispatcher` is started with no option, with `F` as its working directory, and card `<id>` is moved to `work`
- **THEN** within 3 seconds the card has a run claimed by `dispatcher`

#### Scenario: Read once
- **GIVEN** the dispatcher is running
- **WHEN** `C` is changed to name another program in `command`, and card `<id>` is then moved to `work`
- **THEN** `S` is the program started

### Requirement: A file that cannot be read
A configuration file that does not exist, cannot be read, is not UTF-8 or is not valid TOML SHALL be refused as a configuration error, and the message SHALL name the file's path, and for invalid TOML the line, as `line <n>`.

#### Scenario: No such file
- **GIVEN** a stand-in server on `Q`
- **WHEN** the checker runs `kaban-dispatcher --config F/missing.toml`
- **THEN** the exit status is 3, standard error is one `config.invalid` line whose `message` contains `F/missing.toml`, and the stand-in server has received no request

#### Scenario: Not TOML
- **GIVEN** a file `F/bad.toml` whose third line is `actor = `
- **WHEN** the checker runs `kaban-dispatcher --config F/bad.toml`
- **THEN** the exit status is 3 and the `config.invalid` line's `message` contains `line 3`

### Requirement: Errors name the key
Every configuration error about a value SHALL name the key path of the first value found wrong, keys joined by full stops and list positions in square brackets from 0, such as `profiles.stand-in.command[1]`. A key the configuration does not have, at any level, SHALL be refused.

#### Scenario: Unknown key in a profile
- **GIVEN** `C` pointed at `Q` with the extra key `comand = ["S"]` in `stand-in`
- **WHEN** the dispatcher is started
- **THEN** it is refused as a configuration error naming `profiles.stand-in.comand`, and the stand-in server has received no request

#### Scenario: Unknown top-level key
- **GIVEN** `C` with the extra top-level key `judge = "on"`
- **WHEN** the dispatcher is started
- **THEN** it is refused as a configuration error naming `judge`

### Requirement: Top-level keys
The top level SHALL hold `actor` (required), `boards`, `state_dir` (default `"state"`), `skills_dir` (default `"skills"`), `max_runs` (an integer from 1 to 64, default 4), `log_file` (default none), and the tables `server`, `timing` and `profiles`.

#### Scenario: Actor missing
- **GIVEN** `C` without `actor`
- **WHEN** the dispatcher is started
- **THEN** it is refused as a configuration error naming `actor`

#### Scenario: Limit out of range
- **GIVEN** `C` with `max_runs = 0`
- **WHEN** the dispatcher is started
- **THEN** it is refused as a configuration error naming `max_runs`

### Requirement: Actor names
`actor`, and each profile's `reporter`, SHALL be a string of 1 to 100 code points on one line, without leading or trailing whitespace and without control characters. A profile's `reporter` SHALL differ from `actor`.

#### Scenario: Reporter equal to the actor
- **GIVEN** `C` with `reporter = "dispatcher"` in `stand-in`
- **WHEN** the dispatcher is started
- **THEN** it is refused as a configuration error naming `profiles.stand-in.reporter`

#### Scenario: Actor with a line break
- **GIVEN** `C` with `actor = "dis\npatcher"`
- **WHEN** the dispatcher is started
- **THEN** it is refused as a configuration error naming `actor`

### Requirement: Boards to serve
`boards`, when given, SHALL be a list of 1 to 100 distinct board keys, each matching `^[a-z][a-z0-9]{1,19}$`. When left out, every board is served.

#### Scenario: Board key with a capital letter
- **GIVEN** `C` with `boards = ["build", "Spare"]`
- **WHEN** the dispatcher is started
- **THEN** it is refused as a configuration error naming `boards[1]`

### Requirement: Server keys
The table `server` SHALL hold `url` (default `"http://127.0.0.1:4100"`) and `token_file` (default none). `url` SHALL be `http://` or `https://`, a host, an optional port and an optional trailing `/`, with no path, query, fragment or user name.

#### Scenario: Address with a path
- **GIVEN** `C` with `url = "http://127.0.0.1:P/api/v1"`
- **WHEN** the dispatcher is started
- **THEN** it is refused as a configuration error naming `server.url`

#### Scenario: Default address
- **GIVEN** `C` without `url`
- **WHEN** the dispatcher is started
- **THEN** its `dispatcher.started` line has `settings.server.url` `"http://127.0.0.1:4100"`

### Requirement: Timing keys
The table `timing` SHALL hold numbers of seconds, integer or decimal: `sweep_interval` (default 30, 0.1 to 86,400), `stream_silence` (15, 1 to 3,600), `request_timeout` (10, 0.1 to 300), `retry_initial` (1, 0.05 to 60), `retry_max` (30, 0.05 to 3,600), `start_timeout` (30, 0 to 3,600), `kill_grace` (10, 0.1 to 600), `exit_grace` (30, 0 to 3,600), `stop_timeout` (30, 1 to 3,600).

#### Scenario: A boolean is not a number
- **GIVEN** `C` with `sweep_interval = true`
- **WHEN** the dispatcher is started
- **THEN** it is refused as a configuration error naming `timing.sweep_interval`

#### Scenario: Below the range
- **GIVEN** `C` with `retry_initial = 0.01`
- **WHEN** the dispatcher is started
- **THEN** it is refused as a configuration error naming `timing.retry_initial`

### Requirement: Timings that fit together
`retry_max` SHALL be at least `retry_initial`, and `kill_grace` SHALL be less than `stop_timeout`.

#### Scenario: Kill grace longer than the stop
- **GIVEN** `C` with `kill_grace = 20` and `stop_timeout = 10`
- **WHEN** the dispatcher is started
- **THEN** it is refused as a configuration error naming `timing.kill_grace`

### Requirement: Profiles
The table `profiles` SHALL hold 1 to 50 profiles, each a table whose key is the profile's name: 1 to 100 code points on one line without control characters, as a lane's `runner` is.

#### Scenario: No profile
- **GIVEN** `C` without any `[profiles.*]` table
- **WHEN** the dispatcher is started
- **THEN** it is refused as a configuration error naming `profiles`

### Requirement: Profile keys
A profile SHALL hold `command` and `reporter` (both required), and `workdir` (default: the run folder), `timeout` (seconds, 0.1 to 604,800, default 3,600), `max_parallel` (integer, 1 to 64, default 1), `reporter_token_file` (default none), `output_limit` (bytes, integer, 1,024 to 1,073,741,824, default 1,048,576), `env` (default none) and `inherit_env` (default none).

#### Scenario: Reporter missing
- **GIVEN** `C` without `reporter` in `stand-in`
- **WHEN** the dispatcher is started
- **THEN** it is refused as a configuration error naming `profiles.stand-in.reporter`

#### Scenario: Output limit too small
- **GIVEN** `C` with `output_limit = 100` in `stand-in`
- **WHEN** the dispatcher is started
- **THEN** it is refused as a configuration error naming `profiles.stand-in.output_limit`

### Requirement: Command lists
`command` SHALL be a list of 1 to 100 strings, each at most 4,096 code points and without the character U+0000, the first one not empty. Braces SHALL appear only in the placeholders of the `harness-command` spec, `{{` or `}}`.

#### Scenario: Unknown placeholder
- **GIVEN** `C` with `command = ["S", "{cardid}"]`
- **WHEN** the dispatcher is started
- **THEN** it is refused as a configuration error naming `profiles.stand-in.command[1]`

#### Scenario: A lone brace
- **GIVEN** `C` with `command = ["S", "{card"]`
- **WHEN** the dispatcher is started
- **THEN** it is refused as a configuration error naming `profiles.stand-in.command[1]`

#### Scenario: A command given as one string
- **GIVEN** `C` with `command = "S {card}"`
- **WHEN** the dispatcher is started
- **THEN** it is refused as a configuration error naming `profiles.stand-in.command`

### Requirement: The program must exist
The program (the first element of `command`, with placeholders filled in as empty text) SHALL be found at start-up: a name without `/` on the `PATH` the command would get, a path with `/` taken from the configuration file's folder when relative, and in both cases a file the user may run.

#### Scenario: Program not found
- **GIVEN** `C` with `command = ["no-such-program-here"]`
- **WHEN** the dispatcher is started
- **THEN** it is refused as a configuration error naming `profiles.stand-in.command[0]`

### Requirement: Extra environment
`env` SHALL be a table of 0 to 100 strings whose names match `^[A-Za-z_][A-Za-z0-9_]*$` and do not start with `KABAN_`, each value at most 4,096 code points without U+0000.

#### Scenario: A Kaban name in the extra environment
- **GIVEN** `C` with `env = { KABAN_ACTOR = "owner" }` in `stand-in`
- **WHEN** the dispatcher is started
- **THEN** it is refused as a configuration error naming `profiles.stand-in.env.KABAN_ACTOR`

### Requirement: Inherited names
`inherit_env` SHALL be a list of 0 to 100 distinct names matching `^[A-Za-z_][A-Za-z0-9_]*$`, none starting with `KABAN_`: the variables of the dispatcher's own environment that the command also gets ("Environment of the command" in `harness-command`).

#### Scenario: A Kaban name to inherit
- **GIVEN** `C` with `inherit_env = ["CHECK_MARK", "KABAN_TOKEN_FILE"]` in `stand-in`
- **WHEN** the dispatcher is started
- **THEN** it is refused as a configuration error naming `profiles.stand-in.inherit_env[1]`

#### Scenario: Inherited names given as one string
- **GIVEN** `C` with `inherit_env = "CHECK_MARK"` in `stand-in`
- **WHEN** the dispatcher is started
- **THEN** it is refused as a configuration error naming `profiles.stand-in.inherit_env`

### Requirement: Paths
`state_dir`, `skills_dir`, `log_file`, `server.token_file`, and each profile's `workdir` and `reporter_token_file` SHALL be taken from the configuration file's folder when relative. `skills_dir` and every `workdir` SHALL be existing folders. `state_dir` SHALL be created, with mode 0700, if missing, and every folder the dispatcher creates under it SHALL be created with mode 0700.

#### Scenario: Paths follow the configuration, not the working directory
- **GIVEN** an empty folder `G` other than `F`
- **WHEN** the dispatcher is started with `G` as its working directory and `--config F/dispatcher.toml`, and card `<id>` is moved to `work`
- **THEN** the card has a run within 3 seconds, the folder `F/state` exists, and `G` is still empty

#### Scenario: Skills folder missing
- **GIVEN** `C` with `skills_dir = "nowhere"` and no folder `F/nowhere`
- **WHEN** the dispatcher is started
- **THEN** it is refused as a configuration error naming `skills_dir`

#### Scenario: State folder cannot be made
- **GIVEN** `C` with `state_dir = "file.txt/state"` and `F/file.txt` a regular file
- **WHEN** the dispatcher is started
- **THEN** it is refused as a configuration error naming `state_dir`

#### Scenario: Folders under the state directory are private
- **GIVEN** the dispatcher is running and `S` sleeps
- **WHEN** card `<id>` is moved to `work` and 3 seconds pass
- **THEN** `F/state/runs`, `F/state/runs/build`, `F/state/runs/build/<id>` and `F/state/processes` each have mode 0700

### Requirement: Token files
A token file SHALL hold exactly one token, `kaban_` and 64 lowercase hexadecimal characters, followed by at most one line break. A token file that cannot be read, or holds anything else, SHALL be refused as a configuration error whose message names the key and the file's path and holds nothing of the file's content.

#### Scenario: Token file with a line feed
- **GIVEN** the server runs with identity on, and `F/d.token` holds the dispatcher's token and one line feed, named by `server.token_file`
- **WHEN** the dispatcher is started and card `<id>` is moved to `work`
- **THEN** the card has a run claimed by `dispatcher` within 3 seconds

#### Scenario: Token file that is not a token
- **GIVEN** `F/d.token` holds `kaban_secret-typo` and `C` names it as `server.token_file`
- **WHEN** the dispatcher is started
- **THEN** it is refused as a configuration error naming `server.token_file`, and standard error does not contain `secret-typo`

#### Scenario: Token file missing
- **GIVEN** `C` names `reporter_token_file = "none.token"` in `stand-in` and `F/none.token` does not exist
- **WHEN** the dispatcher is started
- **THEN** it is refused as a configuration error naming `profiles.stand-in.reporter_token_file`, whose message contains the file's path

### Requirement: Files only the user may use
The configuration file, and every token file it names, SHALL be checked as opened: it SHALL be refused as a configuration error, naming the file's path (and for a token file its key), when it is not a regular file, a folder included, or when its mode lets the group or others read or write it.

#### Scenario: A token file others may read
- **GIVEN** `F/d.token` holds a token, has mode 0644, and is named by `server.token_file`
- **WHEN** the dispatcher is started
- **THEN** it is refused as a configuration error naming `server.token_file`, whose message contains the file's path

#### Scenario: A configuration file the group may write
- **GIVEN** `C` has mode 0620
- **WHEN** the dispatcher is started
- **THEN** the exit status is 3, standard error is one `config.invalid` line whose `message` contains the path of `C`, and nothing was sent

#### Scenario: A folder in place of a token file
- **GIVEN** `F/d.token` is a folder with mode 0700, named by `server.token_file`, and `F/fifo.token` is a named pipe with mode 0600
- **WHEN** the dispatcher is started, and again with `server.token_file = "fifo.token"`
- **THEN** both are refused as configuration errors naming `server.token_file`, each `message` contains the file's path, and the two messages are the same apart from the path

### Requirement: No tokens in the configuration
A string anywhere in the configuration file that contains `kaban_` followed by 64 hexadecimal characters SHALL be refused as a configuration error naming its key, and the message SHALL NOT contain that text.

#### Scenario: A token pasted into the extra environment
- **GIVEN** `C` with `env = { HARNESS_KEY = "kaban_0123456789abcdef0123456789abcdef0123456789abcdef0123456789abcdef" }` in `stand-in`
- **WHEN** the dispatcher is started
- **THEN** it is refused as a configuration error naming `profiles.stand-in.env.HARNESS_KEY`, and standard error does not contain `0123456789abcdef0123456789abcdef`

### Requirement: Tokens only over a safe address
The dispatcher SHALL keep the Kaban client's rule ("No token in clear text to another host", `cli-basics`): when any token file is named and `url` starts with `http://`, its host SHALL be `127.0.0.1` or `localhost`, and any other host, `[::1]` included, SHALL be refused at start as a configuration error naming `server.url`. A `url` starting with `https://` is not limited by this rule.

#### Scenario: Plain HTTP to another host with a token
- **GIVEN** `C` with `url = "http://kaban.example:4100"` and a valid token file named by `server.token_file`
- **WHEN** the dispatcher is started
- **THEN** it is refused as a configuration error naming `server.url`

#### Scenario: Plain HTTP to the IPv6 loopback address with a token
- **GIVEN** a listener of the checker's on `[::1]:Q` records every connection it accepts, and `C` has `url = "http://[::1]:Q"` and a valid token file named by `reporter_token_file` in `stand-in`
- **WHEN** the dispatcher is started
- **THEN** it is refused as a configuration error naming `server.url`, and the listener has accepted no connection

### Requirement: A token to localhost goes to 127.0.0.1
As the Kaban client does ("A token to localhost goes to 127.0.0.1", `cli-basics`), when any token file is named and `url` is `http://localhost` with or without a port, the dispatcher SHALL connect to `127.0.0.1` at that port and to no other address, whatever `localhost` resolves to on the machine; in particular it SHALL NOT connect to `[::1]`.

#### Scenario: localhost reaches 127.0.0.1 and not the IPv6 loopback address
- **GIVEN** the server runs with identity on at `127.0.0.1:P`, a listener of the checker's on `[::1]:P` records every connection it accepts, and `C` has `url = "http://localhost:P"` and `server.token_file` holding the dispatcher's token
- **WHEN** the dispatcher is started and card `<id>` is moved to `work`
- **THEN** within 3 seconds the card has a run claimed by `dispatcher`, and the listener on `[::1]:P` has accepted no connection

### Requirement: The reporter's token is not the dispatcher's
A profile's `reporter_token_file` SHALL NOT hold the same token as `server.token_file`.

#### Scenario: Same token for both
- **GIVEN** `server.token_file` and `reporter_token_file` in `stand-in` name two files holding the same token
- **WHEN** the dispatcher is started
- **THEN** it is refused as a configuration error naming `profiles.stand-in.reporter_token_file`

### Requirement: Nothing is sent before the configuration is valid
An error in the configuration file SHALL be found before the dispatcher sends any request, starts any command or creates any run folder, and SHALL end the program with exit status 3. A token of another actor, found by the identity check of the `dispatcher-command` spec, SHALL also end it with status 3 before anything is claimed.

#### Scenario: Invalid configuration sends nothing
- **GIVEN** `C` pointed at `Q` with `max_parallel = 0` in `stand-in`
- **WHEN** the dispatcher is started
- **THEN** the exit status is 3, the stand-in server has received no request, and `S` has not been started

### Requirement: Settings in effect are logged
The `dispatcher.started` line SHALL carry `settings`: the whole configuration as a JSON object with every default filled in, paths absolute, and token files as paths only. It SHALL hold no token and no value of any profile's `env`: each `env` value SHALL be written `"***"`, its name kept.

#### Scenario: Defaults are visible
- **GIVEN** `C` without the `timing` table
- **WHEN** the dispatcher is started
- **THEN** the `dispatcher.started` line has `settings.timing.sweep_interval` 30, `settings.timing.stream_silence` 15, `settings.timing.request_timeout` 10, `settings.timing.retry_initial` 1, `settings.timing.retry_max` 30, `settings.timing.start_timeout` 30, `settings.timing.kill_grace` 10, `settings.timing.exit_grace` 30 and `settings.timing.stop_timeout` 30

#### Scenario: Profile defaults are visible
- **GIVEN** `C` as defined
- **WHEN** the dispatcher is started
- **THEN** the `dispatcher.started` line has `settings.max_runs` 4, `settings.profiles.stand-in.max_parallel` 1, `settings.profiles.stand-in.output_limit` 1048576, `settings.profiles.stand-in.workdir` `null` and `settings.state_dir` equal to the absolute path of `F/state`

#### Scenario: Extra environment values are hidden
- **GIVEN** `C` with `env = { HARNESS_MODE = "plan-value-mark" }` and `inherit_env = ["CHECK_MARK"]` in `stand-in`
- **WHEN** the dispatcher is started
- **THEN** the `dispatcher.started` line has `settings.profiles.stand-in.env` equal to `{"HARNESS_MODE": "***"}` and `settings.profiles.stand-in.inherit_env` equal to `["CHECK_MARK"]`, and no line of the log contains `plan-value-mark`
