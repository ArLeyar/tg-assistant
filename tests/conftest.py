"""Fakes instead of telethon: tests run without network, session, or Telegram."""

from datetime import datetime, timezone
from pathlib import Path

import pytest

from poller import Chat, Hub

NOW = datetime(2026, 7, 17, 18, 0, tzinfo=timezone.utc)


class FakeFile:
    def __init__(self, duration=None, mime_type=None):
        self.duration = duration
        self.mime_type = mime_type


class FakeMessage:
    """Minimum set of fields that render() reads."""

    def __init__(self, id, text="", sender_id=1, reply_to_msg_id=None,
                 media=False, voice=False, audio=False, video=False, duration=None,
                 topic_id=None):
        self.id = id
        self.text = text
        self.sender_id = sender_id
        self.reply_to_msg_id = reply_to_msg_id
        self.topic_id = topic_id  # forum topic the message sits in (None outside forums)
        self.date = NOW
        # telethon always sets media for voice/audio/video; the fake must
        # replicate that, otherwise the test skips the download/parse branch.
        self.media = media or voice or audio or video
        self.voice = voice
        self.audio = audio
        self.video = video
        mime = "video/mp4" if video else None
        self.file = FakeFile(duration, mime) if (voice or audio or video) else None
        self.downloaded_to = None

    async def download_media(self, file):
        # Telethon appends the extension itself; mimic that.
        if self.voice or self.audio:
            ext = ".oga"
        elif self.video:
            ext = ".mp4"
        else:
            ext = ".jpg"
        path = Path(f"{file}{ext}")
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b"fake")
        self.downloaded_to = path
        return str(path)


class FakeUser:
    def __init__(self, first_name="John", last_name="Doe"):
        self.first_name = first_name
        self.last_name = last_name


async def _aiter(items):
    for i in items:
        yield i


class FakeClient:
    """Records calls so tests can check HOW it was called, not just the result."""

    def __init__(self, messages: dict | None = None):
        self.messages = messages or {}
        self.iter_calls: list[dict] = []
        self.sent: list[dict] = []
        self.files_sent: list[dict] = []
        self.edited: list[dict] = []
        self.deleted_msgs: list[dict] = []
        self.pinned: list[dict] = []
        self.unpinned: list[dict] = []
        self.forwarded: list[dict] = []
        self.reactions: list = []  # raw SendReactionRequest objects
        self.fail_on_chat: dict[int, Exception] = {}

    def iter_messages(self, chat_id, min_id=0, limit=None, reverse=False):
        self.iter_calls.append(
            {"chat_id": chat_id, "min_id": min_id, "limit": limit, "reverse": reverse}
        )
        if chat_id in self.fail_on_chat:
            raise self.fail_on_chat[chat_id]
        msgs = [m for m in self.messages.get(chat_id, []) if m.id > min_id]
        msgs.sort(key=lambda m: m.id, reverse=not reverse)
        if limit is not None:
            msgs = msgs[:limit]
        return _aiter(msgs)

    async def get_messages(self, chat_id, limit=1):
        msgs = sorted(self.messages.get(chat_id, []), key=lambda m: m.id, reverse=True)
        return msgs[:limit]

    async def get_entity(self, sender_id):
        return FakeUser()

    async def send_message(self, chat_id, text, reply_to=None):
        self.sent.append({"chat_id": chat_id, "text": text, "reply_to": reply_to})
        return FakeMessage(id=9001, text=text)

    async def send_file(self, chat_id, files, caption=None, reply_to=None):
        self.files_sent.append({"chat_id": chat_id, "files": files, "caption": caption,
                                "reply_to": reply_to})
        return FakeMessage(id=9002, text=caption or "")

    async def edit_message(self, chat_id, message_id, text):
        self.edited.append({"chat_id": chat_id, "message_id": message_id, "text": text})

    async def delete_messages(self, chat_id, message_ids):
        self.deleted_msgs.append({"chat_id": chat_id, "ids": message_ids})

    async def pin_message(self, chat_id, message, notify=False):
        self.pinned.append({"chat_id": chat_id, "id": message, "notify": notify})

    async def unpin_message(self, chat_id, message):
        self.unpinned.append({"chat_id": chat_id, "id": message})

    async def forward_messages(self, chat_id, messages, from_peer):
        self.forwarded.append({"chat_id": chat_id, "ids": messages, "from": from_peer})
        return [FakeMessage(id=9003)]

    async def get_input_entity(self, chat_id):
        return chat_id

    async def __call__(self, request):
        # The userbot reaction path sends a raw SendReactionRequest through the client.
        self.reactions.append(request)


@pytest.fixture
def chats():
    return [
        Chat({"alias": "alpha", "id": 111, "name": "Alpha"}),
        Chat({"alias": "beta", "id": 222, "name": "Beta"}),
    ]


@pytest.fixture
def hub(tmp_path, chats):
    h = Hub(tmp_path, chats)
    h.self_id = 111111111
    return h
