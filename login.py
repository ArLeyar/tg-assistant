#!/usr/bin/env python3
"""One-time interactive login that creates the telethon userbot session.

A human must run this once, because Telegram sends an SMS/app code that has to be
typed in (an agent cannot do this step):

    uv run python3 login.py

Reads TG_API_ID / TG_API_HASH / TG_PHONE / TG_SESSION_PATH from ~/.tg-session/.env.
After it succeeds, re-run `python3 install.py` to load the service.
"""

import asyncio
import os
from pathlib import Path

from dotenv import load_dotenv
from telethon import TelegramClient

load_dotenv(Path.home() / ".tg-session" / ".env")


async def main() -> None:
    session = os.environ["TG_SESSION_PATH"]
    client = TelegramClient(session, int(os.environ["TG_API_ID"]), os.environ["TG_API_HASH"])
    await client.start(phone=os.environ["TG_PHONE"])
    me = await client.get_me()
    print(f"Logged in as {me.first_name} (id={me.id}). Session saved to {session}.session")
    await client.disconnect()


if __name__ == "__main__":
    asyncio.run(main())
