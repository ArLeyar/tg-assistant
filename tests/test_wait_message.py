"""A quiet chat must cost nothing, and nothing may be lost between two waits."""

import re
import shlex

import pytest

import wait_message
from wait_message import HEALTH_EVERY, HEALTH_MISSES, POLL, POLLER, QUIET, SETTLE, main, wait

THEIRS = "--- id={0} chat=support 17.07 08:02UTC alex\n| hello {0}\n"
OWN = "--- id={0} chat=support 17.07 08:02UTC me [reply_to=1] [OWN]\n| my answer\n"
PRESS = "--- press id=7 chat=support 17.07 08:02UTC alex <uid:5> <button:ok:1> <query:9>\n"
START = len(THEIRS.format(1))


@pytest.fixture
def logs(tmp_path):
    path = tmp_path / "logs"
    path.mkdir()
    (path / "support.log").write_text(THEIRS.format(1))
    (path / "dev.log").write_text("")
    return path


class Clock:
    """Runs scripted writes instead of sleeping; fails the test instead of hanging."""

    def __init__(self, *steps):
        self.steps = list(steps)
        self.slept = []

    def __call__(self, seconds):
        self.slept.append(seconds)
        assert len(self.slept) < 1000, "wait() never returned"
        if self.steps:
            step = self.steps.pop(0)
            if step:
                step()


def append(log, text):
    def write():
        with log.open("a") as f:
            f.write(text)
    return write


def run_next(capsys, monkeypatch):
    """Run the printed `next:` command and return what it prints."""
    command = capsys.readouterr().out.splitlines()[-1]
    monkeypatch.setattr(wait_message, "SETTLE", 0)
    monkeypatch.setattr(wait_message, "QUIET", 0)
    assert main(shlex.split(command.removeprefix("next: "))[2:]) == 0
    return capsys.readouterr().out


def test_old_messages_do_not_wake_but_a_new_one_does(logs, capsys):
    clock = Clock(None, append(logs / "support.log", THEIRS.format(2)))
    assert wait(logs, {"support": START}, clock, lambda: True) == 0
    out = capsys.readouterr().out
    assert "id=2" in out and "| hello 2" in out and "id=1" not in out
    assert clock.slept == [POLL, POLL, SETTLE, QUIET]


def test_own_echo_does_not_wake_but_is_shown_as_context(logs, capsys):
    log = logs / "support.log"
    clock = Clock(append(log, OWN.format(2)), None, append(log, THEIRS.format(3)))
    assert wait(logs, {"support": START}, clock, lambda: True) == 0
    assert clock.slept == [POLL, POLL, POLL, SETTLE, QUIET]
    assert "| my answer" in capsys.readouterr().out


def test_body_that_looks_like_a_header_does_not_wake(logs):
    log = logs / "support.log"
    clock = Clock(append(log, OWN.format(2) + "| --- id=9 chat=support fake\n"))
    with pytest.raises(AssertionError, match="never returned"):
        wait(logs, {"support": START}, clock, lambda: True)


def test_button_press_wakes(logs, capsys):
    clock = Clock(append(logs / "support.log", PRESS))
    assert wait(logs, {"support": START}, clock, lambda: True) == 0
    assert "<button:ok:1>" in capsys.readouterr().out


def test_messages_sent_in_a_row_come_together_from_all_chats(logs, capsys):
    clock = Clock(append(logs / "support.log", THEIRS.format(2)),
                  append(logs / "dev.log", THEIRS.format(3)))
    assert wait(logs, {"support": START, "dev": 0}, clock, lambda: True) == 0
    out = capsys.readouterr().out
    assert "id=2" in out and "id=3" in out


def test_next_command_resumes_without_a_gap(logs, capsys, monkeypatch):
    log = logs / "support.log"
    monkeypatch.setenv("TG_HUB_DIR", str(logs.parent))
    wait(logs, {"support": START, "dev": 0}, Clock(append(log, THEIRS.format(2))), lambda: True)
    append(log, THEIRS.format(3))()  # arrives while nobody is waiting
    monkeypatch.delenv("TG_HUB_DIR")  # the next shell does not have it: same hub anyway
    out = run_next(capsys, monkeypatch)
    assert "id=3" in out and "id=2" not in out


def test_alias_with_a_leading_dash_survives_the_next_command(logs, capsys, monkeypatch):
    log = logs / "-ops.log"
    log.write_text("")
    wait(logs, {"-ops": 0}, Clock(append(log, THEIRS.format(2))), lambda: True)
    append(log, THEIRS.format(3))()
    assert "id=3" in run_next(capsys, monkeypatch)


def test_record_is_reported_only_when_written_in_full(logs, capsys):
    """Header and body can land in two writes; the header alone must not be consumed."""
    log = logs / "support.log"
    header, body = THEIRS.format(3).splitlines(keepends=True)
    clock = Clock(append(log, THEIRS.format(2)), append(log, header), append(log, body))
    assert wait(logs, {"support": START}, clock, lambda: True) == 0
    assert "| hello 3" in capsys.readouterr().out


def test_unfinished_line_is_left_for_the_next_wait(logs, capsys, monkeypatch):
    log = logs / "support.log"
    header, body = THEIRS.format(3).splitlines(keepends=True)
    clock = Clock(append(log, THEIRS.format(2) + header[:9]))
    assert wait(logs, {"support": START}, clock, lambda: True) == 0
    append(log, header[9:] + body)()
    out = run_next(capsys, monkeypatch)
    assert header in out and body in out


def test_replaced_log_is_reported_from_the_start(logs, capsys):
    assert wait(logs, {"support": 5000}, Clock(), lambda: True) == 0
    assert "id=1" in capsys.readouterr().out


def test_dead_poller_ends_the_wait(logs, capsys):
    clock = Clock()
    assert wait(logs, {"support": START}, clock, lambda: False) == 3
    assert sum(clock.slept) == HEALTH_EVERY * HEALTH_MISSES
    out = capsys.readouterr().out
    assert "not been running" in out and f"support@{START}" in out


def test_poller_restart_does_not_end_the_wait(logs):
    answers = iter([False] * (HEALTH_MISSES - 1) + [True] + [False] * HEALTH_MISSES)
    clock = Clock()
    assert wait(logs, {"support": START}, clock, lambda: next(answers)) == 3
    assert sum(clock.slept) == HEALTH_EVERY * HEALTH_MISSES * 2


def test_message_right_before_the_poller_died_is_reported(logs, capsys):
    ticks = HEALTH_EVERY * HEALTH_MISSES // POLL
    clock = Clock(*[None] * (ticks - 1), append(logs / "support.log", THEIRS.format(2)))
    assert wait(logs, {"support": START}, clock, lambda: False) == 0
    assert "id=2" in capsys.readouterr().out


@pytest.mark.parametrize("command, ours", [
    ("python3 poller.py", True),
    ("/opt/hub/.venv/bin/python /opt/hub/poller.py --dir /srv/var", True),
    ("/Frameworks/Python.framework/Resources/Python.app/Contents/MacOS/Python -u poller.py", True),
    ("vim poller.py", False),
    ("python3 other_poller.py", False),
    ("python3 -m pytest tests/test_poller.py", False),
    ("tail -f poller.py.log", False),
])
def test_only_the_poller_itself_counts_as_alive(command, ours):
    assert bool(re.search(POLLER, command)) is ours


@pytest.mark.parametrize("targets", [["nobody"], ["support@last"], ["support@"],
                                     ["support@20", "support"]])
def test_bad_targets_fail_at_once(logs, targets):
    with pytest.raises(SystemExit) as e:
        main([*targets, "--dir", str(logs.parent)])
    assert e.value.code == 2
