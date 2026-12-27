#!/usr/bin/env python3
"""Block until someone writes in a watched chat, print what arrived, exit.

An agent session runs this as a background command: the command exiting is what wakes the
session, so a quiet chat costs nothing. Unlike a monitor it has no deadline to re-arm.

    python3 wait_message.py support               # from now on
    python3 wait_message.py support@70431 dev     # support: everything after byte 70431

The last line printed is the command for the next wait. It carries the log positions, so
messages that arrive between two waits are reported by the next one, never lost.

Exit codes: 0 a message arrived, 2 bad arguments, 3 the poller is not running.
"""

import argparse
import os
import shlex
import subprocess
import sys
import time
from pathlib import Path

POLL = 5            # seconds between looks at the logs
SETTLE = 20         # people send several messages in a row: report them together
QUIET = 1           # no log growth for this long = the last record is written in full
HEALTH_EVERY = 60   # seconds between checks that the poller is alive
HEALTH_MISSES = 10  # consecutive misses before silence stops meaning "no messages"

# A python process running poller.py itself: not an editor with the file open, not other_poller.py.
# launchd on a Mac, systemd on Linux: the command line is the same on both.
POLLER = r"[Pp]ython[0-9.]* (-[^ ]+ )*([^ ]*/)?poller\.py( |$)"


def read_new(log: Path, position: int) -> "tuple[list[str], int]":
    """Complete lines after byte `position`, and the position after them."""
    if log.stat().st_size < position:
        position = 0  # the log was replaced: repeating messages beats losing them
    with log.open("rb") as f:
        f.seek(position)
        data = f.read()
    data = data[:data.rfind(b"\n") + 1]  # an unfinished line is left for the next read
    return data.decode("utf-8", "replace").split("\n")[:-1], position + len(data)


def has_incoming(lines: "list[str]") -> bool:
    """A record header that is not an echo of our own send. Bodies start with `| `."""
    return any(line.startswith("--- ") and "[OWN]" not in line for line in lines)


def poller_running() -> bool:
    return subprocess.run(["pgrep", "-f", POLLER], stdout=subprocess.DEVNULL).returncode == 0


def next_command(logs: Path, positions: "dict[str, int]") -> str:
    # --dir always: the next shell may have another TG_HUB_DIR, or none
    command = ["python3", str(Path(__file__).resolve()), "--dir", str(logs.parent), "--"]
    return "next: " + shlex.join(command + [f"{alias}@{at}" for alias, at in positions.items()])


def wait(logs: Path, positions: "dict[str, int]", sleep=time.sleep, alive=poller_running) -> int:
    files = {alias: logs / f"{alias}.log" for alias in positions}

    def arrived() -> bool:
        return any(has_incoming(read_new(files[a], at)[0]) for a, at in positions.items())

    def sizes() -> "list[int]":
        return [f.stat().st_size for f in files.values()]

    since_health = misses = 0
    while not arrived():
        if misses >= HEALTH_MISSES:
            print(f"poller.py has not been running for {misses} checks in a row: "
                  "messages are not arriving, see Health in the tg skill")
            print(next_command(logs, positions))
            return 3
        sleep(POLL)
        since_health += POLL
        if since_health >= HEALTH_EVERY:
            since_health = 0
            misses = 0 if alive() else misses + 1
    sleep(SETTLE)
    before = None
    while before != sizes():  # a record caught half-written would lose its body
        before = sizes()
        sleep(QUIET)
    for alias, log in files.items():
        lines, positions[alias] = read_new(log, positions[alias])
        # Own sends stay in: they show whether the message has already been answered
        for line in lines:
            print(line)
    print(next_command(logs, positions))
    return 0


def main(argv: "list[str] | None" = None) -> int:
    p = argparse.ArgumentParser(description="Wait for the next message in Telegram chats")
    p.add_argument("chat", nargs="+", help="alias from chats.yaml, optionally alias@byte")
    p.add_argument("--dir", type=Path, help="hub data directory (default: $TG_HUB_DIR or ./var)",
                   default=Path(os.environ.get("TG_HUB_DIR") or Path(__file__).resolve().parent / "var"))
    args = p.parse_args(argv)
    logs = args.dir.expanduser().resolve() / "logs"
    positions: "dict[str, int]" = {}
    for target in args.chat:
        alias, marker, at = target.partition("@")
        log = logs / f"{alias}.log"
        if not log.is_file():
            p.error(f"no log for chat {alias!r} in {logs}")
        if marker and not (at.isascii() and at.isdigit()):
            p.error(f"{target!r}: the part after @ must be a byte position in the log")
        if alias in positions:
            p.error(f"chat {alias!r} is listed twice")
        positions[alias] = int(at) if marker else log.stat().st_size
    return wait(logs, positions)


if __name__ == "__main__":
    sys.exit(main())
