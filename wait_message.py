#!/usr/bin/env python3
"""Block until someone writes in a watched chat, print what arrived, exit.

An agent session runs this as a background command: the command exiting is what wakes the
session, so a quiet chat costs nothing. Unlike a monitor it has no deadline to re-arm.

    python3 wait_message.py support            # from now on
    python3 wait_message.py support@1012 dev   # support: everything after line 1012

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
HEALTH_EVERY = 60   # seconds between checks that the poller is alive
HEALTH_MISSES = 10  # consecutive misses before silence stops meaning "no messages"


def read_after(log: Path, position: int) -> "tuple[list[str], int]":
    """Complete lines after `position` and the new position (a count of complete lines)."""
    lines = log.read_bytes().split(b"\n")[:-1]  # the tail after the last \n is still being written
    if len(lines) < position:
        position = 0  # the log was replaced: repeating messages beats losing them
    return [line.decode("utf-8", "replace") for line in lines[position:]], len(lines)


def has_incoming(lines: "list[str]") -> bool:
    """A record header that is not an echo of our own send. Bodies start with `| `."""
    return any(line.startswith("--- ") and "[OWN]" not in line for line in lines)


def poller_running() -> bool:
    # launchd on a Mac, systemd on Linux: the process name is the same on both
    return subprocess.run(["pgrep", "-f", "poller.py"], stdout=subprocess.DEVNULL).returncode == 0


def next_command(logs: Path, positions: "dict[str, int]") -> str:
    targets = [f"{alias}@{position}" for alias, position in positions.items()]
    command = ["python3", str(Path(__file__).resolve()), *targets]
    if logs != default_logs():
        command += ["--dir", str(logs.parent)]
    return "next: " + shlex.join(command)


def default_logs() -> Path:
    return Path(os.environ.get("TG_HUB_DIR") or Path(__file__).resolve().parent / "var") / "logs"


def wait(logs: Path, positions: "dict[str, int]", sleep=time.sleep, alive=poller_running) -> int:
    since_health = misses = 0
    while not any(has_incoming(read_after(logs / f"{a}.log", p)[0]) for a, p in positions.items()):
        sleep(POLL)
        since_health += POLL
        if since_health >= HEALTH_EVERY:
            since_health = 0
            misses = 0 if alive() else misses + 1
            if misses >= HEALTH_MISSES:
                print(f"poller.py has not been running for {misses} checks in a row: "
                      "messages are not arriving, see Health in the tg skill")
                print(next_command(logs, positions))
                return 3
    sleep(SETTLE)
    for alias in positions:
        lines, positions[alias] = read_after(logs / f"{alias}.log", positions[alias])
        # Own sends stay in: they show whether the message has already been answered
        for line in lines:
            print(line)
    print(next_command(logs, positions))
    return 0


def main(argv: "list[str] | None" = None) -> int:
    p = argparse.ArgumentParser(description="Wait for the next message in Telegram chats")
    p.add_argument("chat", nargs="+", help="alias from chats.yaml, optionally alias@line")
    p.add_argument("--dir", type=Path, help="hub data directory (default: $TG_HUB_DIR or ./var)")
    args = p.parse_args(argv)
    logs = args.dir / "logs" if args.dir else default_logs()
    positions: "dict[str, int]" = {}
    for target in args.chat:
        alias, _, line = target.partition("@")
        log = logs / f"{alias}.log"
        if not log.is_file():
            p.error(f"no log for chat {alias!r} in {logs}")
        if line and not line.isdigit():
            p.error(f"{target!r}: the part after @ must be a line number")
        positions[alias] = int(line) if line else read_after(log, 0)[1]
    return wait(logs, positions)


if __name__ == "__main__":
    sys.exit(main())
