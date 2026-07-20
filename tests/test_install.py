"""The recipient's two-pass install flow depends entirely on env_ready gating."""

from install import env_mode, env_ready


def test_bot_mode_needs_only_the_token():
    assert env_ready({"MODE": "bot", "TG_BOT_TOKEN": "123:abc"})
    assert not env_ready({"MODE": "bot", "TG_BOT_TOKEN": ""})
    assert not env_ready({"MODE": "bot"})


def test_bot_mode_ignores_userbot_keys():
    """api_id/hash/phone/session must NOT gate a bot install: that was the whole point."""
    assert env_ready({"MODE": "bot", "TG_BOT_TOKEN": "123:abc",
                      "TG_API_ID": "", "TG_API_HASH": "", "TG_PHONE": ""})


def test_userbot_needs_full_credentials():
    full = {"MODE": "userbot", "TG_API_ID": "1", "TG_API_HASH": "h",
            "TG_SESSION_PATH": "/tmp/s", "TG_PHONE": "+15551234567"}
    assert env_ready(full)
    assert not env_ready({**full, "TG_PHONE": "+10000000000"}), "template placeholder accepted"
    for missing in ("TG_API_ID", "TG_API_HASH", "TG_SESSION_PATH", "TG_PHONE"):
        assert not env_ready({**full, missing: ""}), f"{missing} not required"


def test_mode_defaults_to_userbot_when_absent():
    assert env_mode({}) == "userbot"
    assert env_mode({"MODE": " Bot "}) == "bot"
