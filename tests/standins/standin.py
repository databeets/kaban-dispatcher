"""A stand-in harness command for the dispatcher's tests.

It records its arguments, environment, working directory, process group, standard
input, the run folder's files and every signal it receives into the folder named by
`STANDIN_DIR`, then follows the steps in `STANDIN_PLAN` (separated by `;`):

    report:<state>[:<note>]   report an outcome through the Kaban API
    exit:<n>                  exit with that status
    sleep[:<seconds>]         sleep (until ended, without a number)
    ignore-term               ignore SIGTERM from now on (it is still recorded)
    child                     start a child in the group that ignores SIGTERM
    flood:<bytes>             write that many bytes to standard output
    out:<text> / err:<text>   write a line to standard output or standard error
    kill-self:<SIGNAL>        send itself a signal
    wait-file:<path>          wait until a file exists
    touch:<path>              create a file
    title:<text>              edit its card's title through the Kaban API
    marker                    write a marker text that is in no configuration
    wipe-cwd                  delete everything in its working directory
    usr1-exit                 exit 0 when it receives SIGUSR1
"""

import time

STARTED = time.time()  # before the other imports, as close to the start as can be

import http.client  # noqa: E402
import json  # noqa: E402
import os  # noqa: E402
import signal  # noqa: E402
import sys  # noqa: E402
from pathlib import Path  # noqa: E402
from typing import Any  # noqa: E402
from urllib.parse import urlsplit  # noqa: E402

RECORD = Path(os.environ.get("STANDIN_DIR", "."))
PID = os.getpid()


def note_signal(number: int, _frame: Any) -> None:
    with (RECORD / f"signals-{PID}.txt").open("a") as file:
        file.write(f"{signal.Signals(number).name} {time.time()}\n")


def die_by_signal(number: int, frame: Any) -> None:
    note_signal(number, frame)
    signal.signal(number, signal.SIG_DFL)
    os.kill(PID, number)


def api(method: str, path: str, body: dict[str, Any] | None = None) -> Any:
    split = urlsplit(os.environ["KABAN_URL"])
    conn = http.client.HTTPConnection(split.hostname or "", split.port, timeout=10)
    headers = {"Content-Type": "application/json"}
    token = os.environ.get("KABAN_TOKEN")
    if token:
        headers["Authorization"] = f"Bearer {token}"
    data = None if body is None else json.dumps(body).encode()
    conn.request(method, path, body=data, headers=headers)
    response = conn.getresponse()
    answer = json.loads(response.read() or b"null")
    with (RECORD / f"api-{PID}.txt").open("a") as file:
        file.write(f"{method} {path} {response.status}\n")
    return answer


def card_path() -> str:
    return (
        f"/api/v1/boards/{os.environ['KABAN_BOARD']}/cards/{os.environ['KABAN_CARD']}"
    )


def record_start() -> None:
    run_dir = Path(os.environ.get("KABAN_RUN_DIR", "."))
    files: dict[str, str | None] = {}
    for name in ("run.json", "card.json", "skill.md"):
        try:
            files[name] = (run_dir / name).read_text()
        except OSError:
            files[name] = None
    skill_file = os.environ.get("KABAN_SKILL_FILE")
    record = {
        "argv": sys.argv,
        "env": dict(os.environ),
        "cwd": os.getcwd(),
        "pid": PID,
        "pgid": os.getpgid(0),
        "stdin": sys.stdin.buffer.read().decode(),
        "files": files,
        "skill_file_exists": skill_file is not None and Path(skill_file).exists(),
        "time": STARTED,
    }
    (RECORD / f"start-{PID}.json").write_text(json.dumps(record))


def step(action: str, value: str) -> None:
    if action == "report":
        state, _, note = value.partition(":")
        body = {"actor": os.environ["KABAN_ACTOR"], "state": state}
        if note:
            body["note"] = note
        api("POST", f"{card_path()}/runs/{os.environ['KABAN_RUN']}/report", body)
    elif action == "exit":
        sys.stdout.flush()
        os._exit(int(value))
    elif action == "sleep":
        end = time.time() + float(value) if value else None
        while end is None or time.time() < end:
            time.sleep(0.05)
    elif action == "ignore-term":
        signal.signal(signal.SIGTERM, note_signal)
    elif action == "child":
        import subprocess

        env = dict(os.environ, STANDIN_PLAN="ignore-term;sleep")
        child = subprocess.Popen([sys.executable, __file__, "child"], env=env)
        (RECORD / f"child-{PID}.txt").write_text(str(child.pid))
    elif action == "flood":
        sys.stdout.buffer.write(b"x" * int(value))
        sys.stdout.flush()
    elif action == "out":
        print(value, flush=True)
    elif action == "err":
        print(value, file=sys.stderr, flush=True)
    elif action == "kill-self":
        os.kill(PID, getattr(signal, value))
        time.sleep(5)
    elif action == "wait-file":
        while not Path(value).exists():
            time.sleep(0.05)
    elif action == "touch":
        Path(value).write_text("")
    elif action == "wipe-cwd":
        import shutil

        for entry in Path.cwd().iterdir():
            if entry.is_dir() and not entry.is_symlink():
                shutil.rmtree(entry)
            else:
                entry.unlink()
    elif action == "usr1-exit":
        signal.signal(signal.SIGUSR1, lambda number, frame: os._exit(0))
    elif action == "marker":
        print("secret-output-" + "marker", flush=True)
    elif action == "title":
        card = api("GET", card_path())
        body = {"actor": os.environ["KABAN_ACTOR"], "revision": card["revision"]}
        api("PATCH", card_path(), {**body, "title": value})


def main() -> None:
    signal.signal(signal.SIGTERM, die_by_signal)
    if sys.argv[1:2] != ["child"]:
        record_start()
    for item in os.environ.get("STANDIN_PLAN", "").split(";"):
        if item:
            action, _, value = item.partition(":")
            step(action, value)


if __name__ == "__main__":
    main()
