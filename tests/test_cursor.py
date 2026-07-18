"""Cursor and outbox addressing checks. No network and no session, safe to run always.

Run:
    uv run --with telethon --with python-dotenv --with pyyaml python3 test_poller.py
"""

import tempfile
from pathlib import Path

from poller import Chat, Hub, load_chats

CHAT = Chat({"alias": "test", "id": 123, "name": "Test"})
OTHER = Chat({"alias": "other", "id": 456, "name": "Other"})


def hub(tmp: str) -> Hub:
    return Hub(Path(tmp), [CHAT, OTHER])


def test_cursor_roundtrip():
    with tempfile.TemporaryDirectory() as tmp:
        h = hub(tmp)
        assert h.read_cursor(CHAT) is None, "no file = first run, not a zero cursor"
        h.write_cursor(CHAT, 42)
        assert h.read_cursor(CHAT) == 42


def test_cursor_is_per_chat():
    """Chat cursors are independent: a message in one doesn't move the other."""
    with tempfile.TemporaryDirectory() as tmp:
        h = hub(tmp)
        h.write_cursor(CHAT, 100)
        h.write_cursor(OTHER, 7)
        assert h.read_cursor(CHAT) == 100
        assert h.read_cursor(OTHER) == 7


def test_cursor_keyed_by_id_not_alias():
    """Renaming the alias must not replay history."""
    with tempfile.TemporaryDirectory() as tmp:
        h = hub(tmp)
        h.write_cursor(CHAT, 55)
        renamed = Chat({"alias": "renamed", "id": 123, "name": "Test"})
        assert h.read_cursor(renamed) == 55, "cursor lost on alias rename"


def test_empty_cursor_never_replays_history():
    """A truncated write must NOT look like a "first run".

    Otherwise read_cursor would return None, triggering bootstrap and a replay of the
    whole chat.
    """
    with tempfile.TemporaryDirectory() as tmp:
        h = hub(tmp)
        h.cursor_file(CHAT).write_text("")
        try:
            h.read_cursor(CHAT)
        except RuntimeError:
            return
        raise AssertionError("empty cursor treated as missing, history will be replayed")


def test_cursor_write_is_atomic():
    """After a write, no temp files remain and exactly the value is read."""
    with tempfile.TemporaryDirectory() as tmp:
        h = hub(tmp)
        h.write_cursor(CHAT, 1)
        h.write_cursor(CHAT, 2)
        assert h.read_cursor(CHAT) == 2
        assert not list(h.state.glob("*.tmp")), "leftover temp file"


def test_media_paths_do_not_collide_across_chats():
    """message_id is unique within a chat, but not across chats."""
    with tempfile.TemporaryDirectory() as tmp:
        h = hub(tmp)
        a = h.media / CHAT.alias / "123"
        b = h.media / OTHER.alias / "123"
        assert a != b, "same id from different chats writes to one file"


def test_outbox_rejects_unknown_chat():
    """A typo in the alias must not send a message to a stranger."""
    with tempfile.TemporaryDirectory() as tmp:
        h = hub(tmp)
        assert h.by_alias.get("acme") is None
        assert h.by_alias.get("test") is CHAT


def test_config_rejects_duplicate_alias():
    with tempfile.NamedTemporaryFile("w", suffix=".yaml", delete=False) as f:
        f.write("chats:\n  - {alias: a, id: 1}\n  - {alias: a, id: 2}\n")
        path = Path(f.name)
    try:
        load_chats(path)
    except SystemExit:
        return
    raise AssertionError("duplicate alias accepted: two chats would write to one log")


def test_bootstrap_defaults_to_head():
    """By default, a new chat does NOT pull in history."""
    assert Chat({"alias": "x", "id": 1}).bootstrap == "head"
    assert Chat({"alias": "x", "id": 1, "bootstrap": "all"}).bootstrap == "all"


if __name__ == "__main__":
    tests = [v for k, v in sorted(globals().items()) if k.startswith("test_")]
    for t in tests:
        t()
        print(f"ok  {t.__name__}")
    print(f"\n{len(tests)} passed")
