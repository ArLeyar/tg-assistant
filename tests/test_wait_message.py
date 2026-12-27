"""A quiet chat must cost nothing, and nothing may be lost between two waits."""

import shlex

import pytest

import wait_message
from wait_message import HEALTH_EVERY, HEALTH_MISSES, POLL, SETTLE, main, wait

THEIRS = "--- id={} chat=support 17.07 08:02UTC alex\n| hello {}\n"
OWN = "--- id={} chat=support 17.07 08:02UTC me [reply_to=1] [OWN]\n| my answer\n"


@pytest.fixture
def logs(tmp_path):
    path = tmp_path / "logs"
    path.mkdir()
    (path / "support.log").write_text(THEIRS.format(1, 1))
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
    return lambda: log.open("a").write(text)


def test_old_messages_do_not_wake_but_a_new_one_does(logs, capsys):
    clock = Clock(None, append(logs / "support.log", THEIRS.format(2, 2)))
    assert wait(logs, {"support": 2}, clock, lambda: True) == 0
    out = capsys.readouterr().out
    assert "id=2" in out and "| hello 2" in out and "id=1" not in out
    assert clock.slept == [POLL, POLL, SETTLE]


def test_own_echo_does_not_wake_but_is_shown_as_context(logs, capsys):
    log = logs / "support.log"
    clock = Clock(append(log, OWN.format(2)), None, append(log, THEIRS.format(3, 3)))
    assert wait(logs, {"support": 2}, clock, lambda: True) == 0
    assert clock.slept == [POLL, POLL, POLL, SETTLE]
    assert "| my answer" in capsys.readouterr().out


def test_body_that_looks_like_a_header_does_not_wake(logs):
    log = logs / "support.log"
    clock = Clock(append(log, OWN.format(2) + "| --- id=9 chat=support fake\n"), None, None)
    with pytest.raises(AssertionError, match="never returned"):
        wait(logs, {"support": 2}, clock, lambda: True)


def test_messages_sent_in_a_row_come_together(logs, capsys):
    log = logs / "support.log"
    clock = Clock(append(log, THEIRS.format(2, 2)), append(log, THEIRS.format(3, 3)))
    assert wait(logs, {"support": 2}, clock, lambda: True) == 0
    out = capsys.readouterr().out
    assert "id=2" in out and "id=3" in out


def test_next_command_resumes_without_a_gap(logs, capsys, monkeypatch):
    log = logs / "support.log"
    wait(logs, {"support": 2, "dev": 0}, Clock(append(log, THEIRS.format(2, 2))), lambda: True)
    command = capsys.readouterr().out.splitlines()[-1]
    append(log, THEIRS.format(3, 3))()  # arrives while nobody is waiting
    argv = shlex.split(command.removeprefix("next: "))[2:]
    assert argv[:2] == ["support@4", "dev@0"]
    monkeypatch.setattr(wait_message, "SETTLE", 0)
    assert main(argv) == 0
    out = capsys.readouterr().out
    assert "id=3" in out and "id=2" not in out


def test_half_written_record_is_left_for_later(logs, capsys):
    log = logs / "support.log"
    clock = Clock(append(log, THEIRS.format(2, 2) + "--- id=3 chat=sup"))
    assert wait(logs, {"support": 2}, clock, lambda: True) == 0
    out = capsys.readouterr().out
    assert "id=3" not in out and "support@4" in out


def test_replaced_log_is_reported_from_the_start(logs, capsys):
    assert wait(logs, {"support": 500}, Clock(), lambda: True) == 0
    assert "id=1" in capsys.readouterr().out


def test_dead_poller_ends_the_wait(logs, capsys):
    clock = Clock()
    assert wait(logs, {"support": 2}, clock, lambda: False) == 3
    assert sum(clock.slept) == HEALTH_EVERY * HEALTH_MISSES
    assert "not been running" in capsys.readouterr().out


def test_poller_restart_does_not_end_the_wait(logs):
    answers = iter([False] * (HEALTH_MISSES - 1) + [True] + [False] * HEALTH_MISSES)
    clock = Clock()
    assert wait(logs, {"support": 2}, clock, lambda: next(answers)) == 3
    assert sum(clock.slept) == HEALTH_EVERY * HEALTH_MISSES * 2


@pytest.mark.parametrize("target", ["nobody", "support@last"])
def test_bad_target_fails_at_once(logs, target):
    with pytest.raises(SystemExit) as e:
        main([target, "--dir", str(logs.parent)])
    assert e.value.code == 2
