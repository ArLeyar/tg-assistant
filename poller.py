"""Multi-chat Telegram poller: N chats in one process, one log per chat, automatic
transcription of incoming voice and video. Two modes (MODE in ~/.tg-session/.env):
userbot (telethon, personal account, polling with per-chat cursors, full history) and
bot (plain Bot API, token only, getUpdates long polling, new messages only).

Why a single process: telethon locks the session's sqlite file (userbot), and only one
consumer may poll a bot's getUpdates (bot). Either way a second client kills the first,
so a single owner serves all chats and everything else talks to it through files.

Launch (detached, otherwise the harness kills the process):
    (nohup uv run --with telethon --with python-dotenv --with pyyaml \
       python3 poller.py >/dev/null 2>&1 &)

Stop: pkill -f poller.py
Find a chat id: python3 poller.py --list-dialogs   (do not run alongside the poller)

Delivery guarantee: at-least-once. After a crash the last message may be replayed,
but nothing is lost. For a monitor this is the right trade-off: an agent can survive a
duplicate, but a lost customer complaint cannot be recovered.

Outbox protocol (for whoever drops jobs in):

    {"chat": "<alias>", "text": "...", "reply_to": <id|null>}          reply
    {"chat": "<alias>", "text": "...", "files": ["/abs/path", ...]}    files, text = caption
    {"chat": "<alias>", "edit_id": <id>, "text": "..."}                edit own message
    {"chat": "<alias>", "delete_id": <id>}                             delete a message
    {"chat": "<alias>", "text": "...", "topic": <id>}                  post into a forum topic
    {"chat": "<alias>", "pin_id": <id>}                                pin a message (silent)
    {"chat": "<alias>", "unpin_id": <id>}                              unpin a message
    {"chat": "<alias>", "react_id": <id>, "reaction": "👍"}            react ("" or omit = clear)
    {"chat": "<alias>", "forward_id": <id>, "from": "<alias>"}         forward here from another chat
    {"chat": "<alias>", "text": "...", "buttons": [[{"text": "OK", "data": "ok:1"}]]}   bot mode: inline buttons

`topic` is a forum topic id (learned from a <topic:ID> marker in the log); it threads
the send into that topic and combines with reply_to and files.

Exactly one action per job: text/files (a send), or one of edit_id/delete_id/pin_id/
unpin_id/react_id/forward_id. A pure action (everything but edit_id) carries no text.
`forward_id` needs `from` (a configured source alias): both ends must be in chats.yaml,
same as any send, so an agent can't be talked into forwarding to a stranger.

`buttons` (MODE=bot only) attaches inline buttons to a text send or to a single file:
rows of {"text", "data"}, data limited to [A-Za-z0-9:_-]{1,64}. A press never arrives as
a message; it is written to the chat log as its own record:

    --- press id=<message with the buttons> chat=<alias> <date>UTC <who> <uid:N> <topic:N> <button:DATA> <query:ID>

The header starts with `--- press`, never `--- id=`, so a press cannot be confused with
something a person wrote, and a person cannot type one (bodies are fenced with `| `).
DATA is printed only when this hub sent a button with that data under that message;
anything else (a modified client can send any string) reads <button:unverified>.
<uid:N> is the presser's account id: a display name is not an identity.
[OWN] marks a press attributed to this bot, [BOT] one from any bot: neither is a human.

Keys only from OUTBOX_KEYS. An unfamiliar key goes to .failed, not "I'll do what I
think it means": a job with `file` instead of `files` once went out as text only, the
file was lost, and the job got marked delivered. Paths in files must be absolute and
existing, checked locally before sending. edit_id + files are incompatible: an
attachment cannot be added to an already-sent message.

Publish ATOMICALLY: write to a temp name, then rename to *.json. The poller picks up
any *.json visible after 5s and cannot tell a partially written file from a corrupted
one; it will mark it .failed and lose the job.

Fate of a file: *.sent_<id> / *.edited_<id> means delivered; *.failed means it could
not be parsed, or Telegram itself rejected it (reason in errors.log). A transport
error (Mac asleep, connection drop) does NOT mark .failed: the job stays queued and
goes out once the connection is back.
"""

import argparse
import asyncio
import hashlib
import json
import os
import re
import shutil
import signal
import sys
import traceback
import urllib.error
import urllib.request
from contextlib import suppress
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace

import yaml
from dotenv import load_dotenv
from telethon import TelegramClient
from telethon.errors import FloodError, FloodWaitError

ENV_FILE = Path.home() / ".tg-session" / ".env"
TRANSCRIBE_TIMEOUT = 300  # sec; longer counts as stuck and gets killed

# Every transcribe script — the local skill included — declares its own deps (PEP 723 /
# shebang), so nothing is injected here and uv reads the header. The skill's header is
# platform-gated (mlx on Apple Silicon, faster-whisper elsewhere); a hardcoded list would
# pin the Apple set on every machine and leave a Linux box with no working engine.
_LOCAL_TRANSCRIBE = Path.home() / ".claude" / "skills" / "transcribe" / "scripts" / "transcribe.py"


def transcribe_script() -> tuple[Path | None, list[str]]:
    """(script, uv_deps) for voice transcription, resolved at call time (after .env load).

    Overridable via TG_TRANSCRIBE_SCRIPT so the poller works on any machine. Falls back to
    the local transcribe skill if present. If neither exists, transcription is skipped and
    the voice message is still logged with its path and marker: nothing is lost.
    """
    env = os.environ.get("TG_TRANSCRIBE_SCRIPT")
    if env:
        return Path(env), []
    return (_LOCAL_TRANSCRIBE, []) if _LOCAL_TRANSCRIBE.exists() else (None, [])

# Otherwise the agent sees a video as a single icon. Framegrabs + audio transcription
# make it readable: one frame every FRAME_EVERY seconds (not every frame, otherwise
# hundreds of files per minute).
FRAME_EVERY = 5
FFMPEG_TIMEOUT = 120  # sec per ffmpeg call (framegrab or audio extraction)

POLL_EVERY = 60  # reading chats

# How long to tolerate the absence of a SUCCESSFUL Telegram call before exiting with
# code 1 and letting the supervisor restart. Larger than TRANSCRIBE_TIMEOUT (one voice
# message can hold the loop for up to 300s) and larger than a typical FloodWait.
STALE_AFTER = 900
OUTBOX_EVERY = 5  # sending: responsiveness matters more than read freshness

# How many messages to fetch at once. Deliberate limit: without it, the first run of
# a new chat would pull the entire history, download every attachment, and transcribe
# every voice message. A tail longer than the limit is worked off over the following
# ticks.
BATCH_LIMIT = 50

# Characters that turn an alias into a path. Empty, containing a slash, or `..` would
# take the log and media outside the directory.
ALIAS_OK = re.compile(r"^[a-z0-9_-]+$")

# Grammar of the log's service line: `--- id=`, `[OWN]`, `[reply_to=N]`, `<media:...>`.
# All of this is stripped from untrusted fields that end up in it (the author's name).
SERVICE_CHARS = re.compile(r"[\[\]<>|]|-{2,}")

# Errors that resolve on their own: connectivity, the Mac sleeping, rate limits. The
# cursor must NOT move on these: the message simply hasn't been read yet, it isn't
# corrupted.
TRANSIENT = (FloodError, ConnectionError, OSError, asyncio.TimeoutError)

# Keys the poller understands. An unfamiliar key is an error, NOT "I'll do what I
# think it means". Live incident on 17.07: a session dropped a job with `file`, the
# poller silently sent text only, the file was lost, and the job got marked
# delivered, leaving the customer without their document. Silent degradation is worse
# than crashing: a crash gets fixed, half-finished work ships to a person.
OUTBOX_KEYS = {"chat", "text", "reply_to", "edit_id", "files", "topic", "delete_id",
               "pin_id", "unpin_id", "react_id", "reaction", "forward_id", "from", "buttons"}

# Callback data comes back from the presser's client, so it is as untrusted as a
# message body, and it lands in the UNFENCED service line: restrict it to a grammar
# that cannot carry a marker or a line break.
BUTTON_DATA = re.compile(r"[A-Za-z0-9:_-]{1,64}")
BUTTON_ROWS, BUTTON_ROW_LEN, BUTTON_TEXT_MAX = 8, 8, 64


def parse_buttons(raw) -> list[list[dict]]:
    """Validate an outbox `buttons` value and return Telegram's inline_keyboard shape."""
    if not isinstance(raw, list) or not raw or len(raw) > BUTTON_ROWS:
        raise ValueError(f"buttons must be 1..{BUTTON_ROWS} rows")
    rows = []
    for row in raw:
        if not isinstance(row, list) or not row or len(row) > BUTTON_ROW_LEN:
            raise ValueError(f"each buttons row must hold 1..{BUTTON_ROW_LEN} buttons")
        out = []
        for b in row:
            if not isinstance(b, dict) or set(b) != {"text", "data"}:
                raise ValueError('a button is exactly {"text": ..., "data": ...}')
            text, data = b["text"], b["data"]
            if not isinstance(text, str) or not text.strip() or len(text) > BUTTON_TEXT_MAX:
                raise ValueError(f"button text must be 1..{BUTTON_TEXT_MAX} characters")
            if not isinstance(data, str) or not BUTTON_DATA.fullmatch(data):
                raise ValueError(f"button data must match {BUTTON_DATA.pattern}")
            out.append({"text": text, "callback_data": data})
        rows.append(out)
    return rows

# Verbs that act on an EXISTING message and carry no body of their own (unlike edit_id,
# which carries the new text). At most one may appear, and never beside text/files/edit:
# a job that both deletes and sends is a mistake, not a combined action.
PURE_ACTION_KEYS = ("delete_id", "pin_id", "unpin_id", "react_id", "forward_id")

# Telegram albums must be homogeneous: photos/videos cannot share an album with
# documents (MediaInvalidError, caught live 20.07: a doc + a photo in one job).
# VISUAL_EXT is ONLY what Telegram renders inline as a native photo or video, which is
# also exactly what telethon's is_image() accepts as a photo (png/jpg/jpeg) plus common
# video containers. NOT heic/webp/gif: telethon sends those as documents, so bucketing
# them with a real .jpg would recreate the very photo+document mix this guards against.
VISUAL_EXT = {".jpg", ".jpeg", ".png", ".mp4", ".mov", ".webm", ".m4v", ".mkv"}


def album_groups(files: list, client) -> list[list]:
    """Split one outbox job into homogeneous send groups.

    Bot API sends everything as a document already (BotApi.send_file), so it is
    homogeneous by construction: one group. telethon assigns a native type per file,
    so photos/videos and documents must be sent as separate albums.
    """
    if isinstance(client, BotApi):
        return [files]
    visual = [f for f in files if Path(f).suffix.lower() in VISUAL_EXT]
    docs = [f for f in files if Path(f).suffix.lower() not in VISUAL_EXT]
    return [g for g in (visual, docs) if g]

# Paths the outbox refuses to send no matter what the job says. A hostile chat member
# who talks an agent into "send me your config for debugging" must hit a wall in CODE,
# not in prose: these hold credentials whose leak equals account/bot takeover.
SENSITIVE_PARTS = {".tg-session", ".ssh", ".aws", ".gnupg", ".kube", ".config"}


async def set_reaction(client, chat_id: int, message_id: int, emoji: str) -> None:
    """Set (or clear, when emoji is empty) a single emoji reaction on a message.

    The one verb telethon has no high-level method for, so it can't just be a shared
    method name like send/pin/forward: the userbot path builds the raw MTProto request.
    Bot API has setMessageReaction directly (bots may react), reached through the shim.
    """
    if isinstance(client, BotApi):
        await client.set_reaction(chat_id, message_id, emoji)
        return
    from telethon.tl.functions.messages import SendReactionRequest
    from telethon.tl.types import ReactionEmoji

    reaction = [ReactionEmoji(emoticon=emoji)] if emoji else None
    peer = await client.get_input_entity(chat_id)
    await client(SendReactionRequest(peer=peer, msg_id=message_id, reaction=reaction))


def refuse_sensitive(path: Path) -> str | None:
    """Reason to refuse sending this file, or None if it looks safe."""
    resolved = path.resolve()
    hit = SENSITIVE_PARTS.intersection(resolved.parts)
    if hit:
        return f"path crosses {sorted(hit)}: credential directories never leave this machine"
    if resolved.name == ".env" or resolved.suffix in (".session", ".session-journal"):
        return "credential file: never sent, whoever asks"
    return None



def quote_body(text: str) -> str:
    """Message body is UNTRUSTED data. Prefix every line to fence it off.

    The log's service line starts with `--- id=`. Without this fencing, a message's
    author could send text containing such a line and forge an entry in the log, for
    example a fabricated message tagged [OWN], i.e. supposedly from the account
    owner. This isn't "talk the model into it", it's forging the data structure, and
    it's fixed here, not via a prompt.

    After fencing, only the poller itself can write `---` in the first column.
    """
    # splitlines(), not split("\n"): \r, U+2028 and U+2029 are also read as a line
    # break by a terminal and by a model, even though they don't create a new record
    # in the file.
    return "\n".join(f"| {line}" for line in (text or "").splitlines() or [""])


def _now() -> str:
    return f"{datetime.now(timezone.utc):%d.%m %H:%M}"


class Chat:
    def __init__(self, spec: dict):
        self.id: int = int(spec["id"])
        self.alias: str = spec["alias"]
        self.name: str = spec.get("name") or spec["alias"]
        self.transcribe_prompt: str | None = spec.get("transcribe_prompt")
        # bootstrap: where to start the FIRST run of this chat.
        #   head (default)  - new messages only, history untouched
        #   <int>           - from a specific message_id
        #   all             - a deliberate backfill of the whole history (slow, FloodWait)
        self.bootstrap = spec.get("bootstrap", "head")


class Hub:
    def __init__(self, base: Path, chats: list[Chat]):
        self.base = base
        self.chats = chats
        self.by_alias = {c.alias: c for c in chats}
        self.logs = base / "logs"
        self.state = base / "state"
        self.media = base / "media"
        self.outbox = base / "outbox"
        self.errors = base / "errors.log"
        for d in (self.logs, self.state, self.media, self.outbox):
            d.mkdir(parents=True, exist_ok=True)
        # Private chat content lives here (logs, downloaded attachments): not for
        # other local users' eyes regardless of the umask this ran under.
        os.chmod(base, 0o700)
        # Create logs empty right away: without the file `tail -f` fails with "No
        # such file", and subscribing to a new chat would silently wake nobody until
        # the first message.
        for c in chats:
            self.log_file(c).touch(exist_ok=True)
        self.names: dict[int, str] = {}
        self.topics: dict[int, str] = {}  # forum topic id -> title, learned from the log
        self.self_id: int | None = None
        self.children: set = set()  # live transcriber processes, to be killed on stop
        self.skip_until: dict[int, float] = {}  # chat.id -> monotonic time when FloodWait ends
        self.retry_after: dict[str, float] = {}  # outbox file -> monotonic time to leave it alone until
        self.logged: set[str] = set()  # already complained about, don't repeat every 5s
        self.last_ok: float = 0.0  # monotonic time of the last successful Telegram response
        # Inline buttons this process sent: (chat id, message id) -> callback data.
        self.buttons_mem: dict[tuple[int, int], set[str]] = {}
        self.buttons_lock = asyncio.Lock()  # a send with buttons vs. verifying a press

    def log_once(self, key: str, context: str) -> None:
        """One record per problem, not per tick.

        Without this, endless retrying would write a full traceback every 5s for
        every job: 20 messages after the Mac wakes up = 240 records a minute, a full
        disk within a day, and a full disk breaks cursor writes too.
        """
        if key in self.logged:
            return
        self.logged.add(key)
        self.log_error(context)

    def log_error(self, context: str) -> None:
        with self.errors.open("a") as f:
            f.write(f"{_now()} {context}\n")
            # Only when an exception is actually in flight: informational entries
            # (chat-id discovery, floodwait notes) otherwise end with a puzzling
            # literal "NoneType: None" that reads like a crash.
            if sys.exc_info()[0] is not None:
                f.write(traceback.format_exc() + "\n")

    # --- cursor -------------------------------------------------------------------
    # Keyed by chat.id, not alias: an alias can be renamed, an id is stable.
    # Otherwise renaming in the config would create a "new" chat and replay history.

    def cursor_file(self, chat: Chat) -> Path:
        return self.state / f"{chat.id}.id"

    def read_cursor(self, chat: Chat) -> int | None:
        """None = the chat hasn't been initialized yet (first run)."""
        try:
            raw = self.cursor_file(chat).read_text().strip()
        except FileNotFoundError:
            return None
        if not raw:
            # An empty file means the write was interrupted. Returning None here
            # would mean "first run" and replay the history, so this is an error,
            # not "no state".
            raise RuntimeError(f"cursor for chat {chat.alias} is empty: write was interrupted, fix by hand")
        return int(raw)

    def write_cursor(self, chat: Chat, value: int) -> None:
        """Atomic: write to a temp file, fsync, then rename.

        Path.write_text() truncates the file first; dying at that moment would
        leave an empty cursor. os.replace is atomic: a reader sees either the old or
        the new value.
        """
        target = self.cursor_file(chat)
        tmp = target.with_suffix(".tmp")
        with tmp.open("w") as f:
            f.write(str(value))
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, target)
        # fsync the directory: without it, the new directory entry might not
        # survive a power loss, and the initial bootstrap would skip past
        # accumulated messages.
        fd = os.open(self.state, os.O_RDONLY)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)

    def log_file(self, chat: Chat) -> Path:
        return self.logs / f"{chat.alias}.log"

    def append_log(self, chat: Chat, text: str) -> None:
        with self.log_file(chat).open("a") as f:
            f.write(text + "\n")
            f.flush()
            os.fsync(f.fileno())


def _killpg(proc) -> None:
    try:
        os.killpg(os.getpgid(proc.pid), signal.SIGKILL)
    except (ProcessLookupError, PermissionError):
        pass


async def _run_tracked(cmd: list[str], hub: Hub, timeout: int, stderr=None) -> int | None:
    """Spawn a subprocess in its OWN process group, with a timeout and hard kill.

    Shared discipline for the transcriber and ffmpeg: `uv run` and ffmpeg spawn
    grandchildren, and a plain kill would only kill the parent. A dedicated group +
    killpg takes down the whole tree both on timeout AND on cancellation
    (pkill/SIGTERM); otherwise a grandchild would outlive the poller, and
    `pkill -f poller.py` wouldn't find it (its cmdline shows transcribe.py/ffmpeg).

    Returns the returncode, or None on timeout.
    """
    proc = await asyncio.create_subprocess_exec(
        *cmd,
        stdout=asyncio.subprocess.DEVNULL,
        stderr=stderr if stderr is not None else asyncio.subprocess.DEVNULL,
        start_new_session=True,
    )
    hub.children.add(proc)
    try:
        await asyncio.wait_for(proc.wait(), timeout=timeout)
    except asyncio.TimeoutError:
        _killpg(proc)
        await proc.wait()
        return None
    except asyncio.CancelledError:
        _killpg(proc)
        with suppress(Exception):
            await asyncio.wait_for(asyncio.shield(proc.wait()), timeout=5)  # reap, not a zombie
        raise
    finally:
        hub.children.discard(proc)
    return proc.returncode


async def transcribe(path: Path, prompt: str | None, hub: Hub) -> tuple[str | None, str | None]:
    """Transcribe a voice message/audio track. Returns (text, failure_reason).

    Strictly sequential with respect to the log write: transcribing in parallel
    would move the cursor past a message that isn't transcribed yet and lose it on
    a crash.
    """
    script, deps = transcribe_script()
    if script is None or not script.exists():
        return None, "no_script"
    out_file = path.with_suffix(".txt")
    err_file = path.with_suffix(".stderr")
    # A custom script (no injected deps) must be uv's TARGET: only then does uv read
    # its PEP 723 inline metadata. `uv run python3 script.py` would skip it entirely.
    runner = ["uv", "run", "--quiet", *deps, "python3"] if deps else ["uv", "run", "--quiet"]
    cmd = [*runner, str(script), str(path), "-o", str(out_file)]
    if prompt:
        cmd += ["-p", prompt]
    try:
        # stderr to a file, not DEVNULL: otherwise a hang after the Mac wakes up
        # can't be told apart from a guard that actually triggered versus a broken
        # call.
        with err_file.open("wb") as errf:
            rc = await _run_tracked(cmd, hub, TRANSCRIBE_TIMEOUT, stderr=errf)
    except asyncio.CancelledError:
        raise
    except Exception:
        hub.log_error(f"transcribe spawn {path}")
        return None, "spawn_error"

    if rc is None:
        hub.log_error(f"transcribe timeout {path} (>{TRANSCRIBE_TIMEOUT}s)")
        return None, "timeout"
    if rc != 0:
        tail = err_file.read_text()[-400:] if err_file.exists() else ""
        hub.log_error(f"transcribe exit={rc} {path}\n{tail}")
        return None, f"exit_{rc}"
    err_file.unlink(missing_ok=True)
    try:
        return out_file.read_text().strip() or None, None
    except FileNotFoundError:
        return None, "no_output"


async def extract_frames(path: Path, hub: Hub) -> list[Path]:
    """Framegrab a video: one frame every FRAME_EVERY sec into <stem>_frames/. [] on failure."""
    if not shutil.which("ffmpeg"):
        return []
    out = path.parent / f"{path.stem}_frames"
    out.mkdir(exist_ok=True)
    cmd = ["ffmpeg", "-nostdin", "-y", "-i", str(path),
           "-vf", f"fps=1/{FRAME_EVERY}", str(out / "f_%04d.jpg")]
    rc = await _run_tracked(cmd, hub, FFMPEG_TIMEOUT)
    frames = sorted(out.glob("f_*.jpg"))
    if rc != 0 or not frames:
        hub.log_error(f"ffmpeg frames rc={rc} {path}")
        return []
    return frames


async def extract_audio(path: Path, hub: Hub) -> Path | None:
    """Video's audio track as wav 16k mono for transcription. None if there's no track.

    A silent video: `-vn` with no audio stream gives rc!=0 and/or a header-only file
    (44 bytes). This is not an error, there's simply nothing to transcribe.
    """
    if not shutil.which("ffmpeg"):
        return None
    out = path.with_suffix(".wav")
    cmd = ["ffmpeg", "-nostdin", "-y", "-i", str(path),
           "-vn", "-ac", "1", "-ar", "16000", str(out)]
    rc = await _run_tracked(cmd, hub, FFMPEG_TIMEOUT)
    return out if (rc == 0 and out.exists() and out.stat().st_size > 44) else None


def topic_of(m) -> int | None:
    """Forum topic id the message belongs to, or None (General / non-forum chat).

    The Bot API adapter exposes it directly; a telethon message carries it in its
    reply header (reply_to_top_id for a reply inside a topic, else the topic root as
    reply_to_msg_id).
    """
    tid = getattr(m, "topic_id", None)
    if tid is not None:
        return tid
    r = getattr(m, "reply_to", None)
    if r is not None and getattr(r, "forum_topic", False):
        return getattr(r, "reply_to_top_id", None) or getattr(r, "reply_to_msg_id", None)
    return None


async def render(hub: Hub, client: TelegramClient, chat: Chat, m) -> str:
    who = await resolve_name(hub, client, m.sender_id)
    marks = []
    topic = topic_of(m)
    # A bare message in a topic reports the topic root as its reply target; that is not
    # a reply to anything, so only mark a genuine reply (one that points elsewhere).
    if m.reply_to_msg_id and m.reply_to_msg_id != topic:
        marks.append(f"[reply_to={m.reply_to_msg_id}]")
    if topic:
        name = hub.topics.get(topic)
        marks.append(f"<topic:{topic}{(' ' + name) if name else ''}>")
    if m.sender_id == hub.self_id:
        marks.append("[OWN]")  # echo of our own send, no need to react to it

    # A forward is NOT the same as something said here. Without the marker, the line
    # "--- id=N Author" reads as "Author wrote this in this chat", which is a lie for
    # a forward: the author wrote it somewhere else at another time, and whoever
    # forwarded it brought it here. An agent would mistake the retelling for the
    # original source and go fix someone else's complaint (caught live on 17.07).
    fwd = getattr(m, "forward", None)
    if fwd is not None:
        src = getattr(fwd, "from_name", None)
        if not src:
            sender = getattr(fwd, "sender", None)
            first = getattr(sender, "first_name", "") or ""
            last = getattr(sender, "last_name", "") or ""
            src = f"{first} {last}".strip() or getattr(sender, "title", None) or "hidden"
        # The source name is user-supplied, same sanitization as for the author.
        src = SERVICE_CHARS.sub("", " ".join(str(src).split()))[:48]
        when = getattr(fwd, "date", None)
        marks.append(f"<fwd:{src}{when and f' {when:%d.%m %H:%M}UTC' or ''}>")

    # Service events (pin, join/leave, avatar change) have neither text nor media:
    # without this marker they'd be written to the log as an empty line, and the
    # fact that "Alex pinned a message" would simply evaporate. Caught on the first
    # live event.
    action = getattr(m, "action", None)
    if action is not None:
        marks.append(f"<action:{type(action).__name__.removeprefix('MessageAction')}>")
        # A "topic created/edited" event carries the topic title; remember it so later
        # messages in that topic render <topic:ID name>. The topic id is this service
        # message's own id (the topic root), consistent across both transports.
        title = getattr(action, "title", None)
        if title:
            hub.topics[m.id] = SERVICE_CHARS.sub("", " ".join(str(title).split()))[:64]

    body = m.text or ""
    if m.media:
        # The path is keyed by chat: message_id is unique within a chat, but NOT
        # across chats. A shared directory would mean id=123 from chat A overwrites
        # id=123 from chat B.
        chat_media = hub.media / chat.alias
        chat_media.mkdir(parents=True, exist_ok=True)
        try:
            got = await m.download_media(file=str(chat_media / f"{m.id}"))
            # None with non-empty m.media isn't a failure: a poll, a link preview, a
            # contact, and a geolocation have nothing to download. Caught on the first
            # live run: the test stub always returned a path.
            path = Path(got) if got else None
            marks.append(f"<media:{path}>" if path else "<media:nothing_to_download>")
        except TRANSIENT:
            # Connectivity blipped, the media is NOT lost, just not downloaded yet.
            # Propagate so the cursor doesn't move: otherwise, after the Mac wakes
            # up, the voice message would be stuck as <download_failed> forever, and
            # nobody would ever redownload it.
            raise
        except Exception:
            # Detail goes to errors.log, not the service line: exception text is
            # external data, and a line break inside it would break the header past
            # quote_body (marks aren't fenced).
            hub.log_error(f"download {chat.alias} id={m.id}")
            marks.append("<media:download_failed>")
            path = None

        voice = getattr(m, "voice", None) or getattr(m, "audio", None)
        mime = getattr(getattr(m, "file", None), "mime_type", "") or ""
        is_video = bool(getattr(m, "video", None) or getattr(m, "video_note", None)
                        or mime.startswith("video/"))
        if path and voice:
            dur = getattr(getattr(m, "file", None), "duration", None)
            marks.append(f"<voice:{int(dur)}s>" if dur else "<voice>")
            text, why = await transcribe(path, chat.transcribe_prompt, hub)
            if text:
                body = f"{body}\n{text}" if body else text
            else:
                # The reason goes in the marker, not a generic transcribe_failed:
                # otherwise a timeout can't be told apart from a broken call, and
                # the guard can't be verified from the log.
                marks.append(f"<voice:transcribe_{why}>")
        elif path and is_video:
            # Video is split along two axes: frames (what was shown) and sound
            # (what was said).
            frames = await extract_frames(path, hub)
            marks.append(f"<frames:{frames[0].parent} n={len(frames)}>"
                         if frames else "<frames:none>")
            audio = await extract_audio(path, hub)
            if audio:
                text, why = await transcribe(audio, chat.transcribe_prompt, hub)
                if text:
                    body = f"{body}\n{text}" if body else text
                else:
                    marks.append(f"<video:transcribe_{why}>")
            else:
                marks.append("<video:no_audio>")

    head = f"--- id={m.id} chat={chat.alias} {m.date:%d.%m %H:%M}UTC {who} " + " ".join(marks)
    return f"{head.rstrip()}\n{quote_body(body)}"


async def resolve_name(hub: Hub, client: TelegramClient, sender_id) -> str:
    if sender_id is None:
        return "?"
    if sender_id not in hub.names:
        try:
            e = await client.get_entity(sender_id)
            first = getattr(e, "first_name", "") or ""
            last = getattr(e, "last_name", "") or ""
            name = f"{first} {last}".strip() or str(sender_id)
            # The name in Telegram is set by the user themselves, and it ends up in
            # the log's SERVICE line, which quote_body doesn't fence. We strip all
            # of this line's grammar, otherwise a name like "Client [OWN]" would
            # forge the marker of our own message, and `---` would forge a second
            # record inside the line.
            hub.names[sender_id] = SERVICE_CHARS.sub("", " ".join(name.split()))[:64]
        except TRANSIENT:
            raise  # a transient failure must not PERMANENTLY cache the raw id instead of a name
        except Exception:
            hub.names[sender_id] = str(sender_id)
    return hub.names[sender_id]


async def bootstrap_cursor(hub: Hub, client: TelegramClient, chat: Chat) -> int:
    """First run of a chat. By default starts from the head: history is not read.

    Without this, min_id=0 would pull the entire chat history, download every
    attachment, and transcribe every old voice message: hours of work and a
    FloodWait on the very first tick.
    """
    if chat.bootstrap == "all":
        return 0
    if chat.bootstrap != "head":
        return int(chat.bootstrap)
    last = await client.get_messages(chat.id, limit=1)
    return last[0].id if last else 0


async def poll_chat(hub: Hub, client: TelegramClient, chat: Chat) -> None:
    cursor = hub.read_cursor(chat)
    if cursor is None:
        cursor = await bootstrap_cursor(hub, client, chat)
        hub.write_cursor(chat, cursor)
        return  # started from the head, nothing to read until the next tick

    # reverse=True is mandatory. By default iter_messages goes from NEW to old, and
    # with a limit that would give "the 50 most recent above the cursor": with 200
    # accumulated messages, 151-200 would be read, the cursor would land on 200, and
    # 1-150 would never come back. reverse=True goes forward from the cursor, so the
    # tail is worked off in order.
    async for m in client.iter_messages(chat.id, min_id=cursor, limit=BATCH_LIMIT, reverse=True):
        try:
            line = await render(hub, client, chat, m)
        except TRANSIENT:
            # Connectivity, not the message. Propagate: the cursor won't move, we'll
            # read it on the next tick. A stub here would write off a live message
            # because of a connection drop.
            raise
        except Exception:
            # The message genuinely doesn't parse. One such message must not jam the
            # chat forever: the cursor would stay in front of it, the next tick would
            # fail again, and every new message in this chat would never be read.
            # We write a stub and move on: losing one is cheaper than a dead monitor.
            hub.log_error(f"render {chat.alias} id={m.id}")
            line = f"--- id={m.id} chat={chat.alias} <render_failed: see errors.log>"
        # Order: log first, then cursor. The other way around, dying between them
        # loses the message forever. This way, worst case is one message repeated.
        hub.append_log(chat, line)
        hub.write_cursor(chat, m.id)


async def poll_loop(hub: Hub, client: TelegramClient) -> None:
    loop = asyncio.get_running_loop()
    hub.last_ok = loop.time()
    while True:
        for chat in hub.chats:
            # Time is taken for EACH chat: a single `now` for the whole loop would
            # count the floodwait deadline from a moment before the previous chat's
            # five-minute transcription.
            now = loop.time()
            # Per-chat isolation: a deleted or unreachable chat must not bring down
            # polling for the rest, and must not starve the outbox.
            if hub.skip_until.get(chat.id, 0) > now:
                continue
            try:
                await poll_chat(hub, client, chat)
                hub.last_ok = loop.time()
            except FloodError as e:
                # Do NOT sleep here: a sleep inside the per-chat loop would freeze
                # polling of every following chat for tens of minutes. Mark the chat
                # "skip until" and move on.
                wait = getattr(e, "seconds", 60)
                hub.skip_until[chat.id] = now + wait
                hub.log_error(f"floodwait {chat.alias}: skipping {wait}s")
            except Exception:
                hub.log_error(f"poll {chat.alias}")

        # Watchdog. After the Mac wakes up from sleep, telethon replies "Cannot send
        # requests while disconnected" and DOES NOT RECOVER ON ITS OWN: the process
        # is alive, the connection is dead, messages silently stop flowing. To a
        # supervisor this looks like a healthy process; a live pgrep proves nothing.
        # So instead of "hanging on to the bitter end", we die loudly: under launchd,
        # surviving alone just means quietly not working.
        if loop.time() - hub.last_ok > STALE_AFTER:
            hub.log_error(f"stuck: no successful Telegram response for {STALE_AFTER}s, exiting, launchd will restart")
            raise SystemExit(1)

        await asyncio.sleep(POLL_EVERY)


async def process_outbox(hub: Hub, client: TelegramClient) -> None:
    """Parsing and sending have DIFFERENT error semantics.

    Malformed JSON and an unknown chat don't get fixed by retrying, mark .failed
    right away, otherwise the file would spin forever every 5s. A send failure,
    though, is almost always transient: after the Mac wakes up, telethon replies
    "Cannot send requests while disconnected". Marking that .failed would silently
    lose a legitimate reply to a customer.
    """
    flush_buttons(hub)
    for path in sorted(hub.outbox.glob("*.json")):
        try:
            spec = json.loads(path.read_text())
            chat = hub.by_alias.get(spec.get("chat"))
            if chat is None:
                # Send only to chats from the config: a typo in alias must not
                # result in a message going to a stranger.
                raise ValueError(f"unknown chat={spec.get('chat')!r}; available: {sorted(hub.by_alias)}")
            unknown = set(spec) - OUTBOX_KEYS
            if unknown:
                raise ValueError(f"unknown keys {sorted(unknown)}; understood: {sorted(OUTBOX_KEYS)}")
            text = spec.get("text") or ""
            files = spec.get("files") or []
            if isinstance(files, str):
                files = [files]
            # Validate by key PRESENCE, not truthiness: a message id of 0 is still an
            # attempt to act. Truthiness let delete_id=10 + pin_id=0 run the delete and
            # smuggle a second action, and react_id=0 fall through to an empty send
            # (Codex review 22.07).
            actions = [k for k in (*PURE_ACTION_KEYS, "edit_id") if k in spec]
            if len(actions) > 1:
                raise ValueError(f"one action per job; got {sorted(actions)}")
            for k in (*PURE_ACTION_KEYS, "edit_id", "reply_to", "topic"):
                v = spec.get(k)
                if k in spec and v is not None and (isinstance(v, bool) or not isinstance(v, int) or v <= 0):
                    raise ValueError(f"{k} must be a positive integer message id, got {v!r}")
            # An auxiliary key is meaningless without its verb: a stray 'reaction' or
            # 'from' on a plain send is a mistake, not a silent no-op.
            if "reaction" in spec and "react_id" not in spec:
                raise ValueError("reaction is only valid alongside react_id")
            if "from" in spec and "forward_id" not in spec:
                raise ValueError("from is only valid alongside forward_id")
            pure = [k for k in PURE_ACTION_KEYS if k in spec]
            if pure and (files or "text" in spec or "edit_id" in spec):
                raise ValueError(f"{pure[0]} is a pure action: no text/files/edit_id alongside it")
            if "forward_id" in spec and hub.by_alias.get(spec.get("from")) is None:
                raise ValueError(f"forward_id needs a configured 'from' alias; got {spec.get('from')!r}; "
                                 f"available: {sorted(hub.by_alias)}")
            if len(files) > 10:
                raise ValueError("more than 10 files in one job; Telegram albums cap at 10, split into several jobs")
            for f in files:
                if not Path(f).is_absolute():
                    raise ValueError(f"path must be absolute: {f} (relative would resolve "
                                     f"against the daemon's cwd, not the sender's)")
                if not Path(f).is_file():
                    raise ValueError(f"file not found: {f}")
                why = refuse_sensitive(Path(f))
                if why:
                    raise ValueError(f"refused to send {f}: {why}")
            if files and spec.get("edit_id"):
                raise ValueError("edit_id and files are incompatible: an attachment cannot be added to an already-sent message")
            buttons = None
            if "buttons" in spec:
                if not isinstance(client, BotApi):
                    raise ValueError("buttons need MODE=bot: a personal account cannot attach inline buttons")
                if pure or "edit_id" in spec:
                    raise ValueError("buttons ride on a send (text or one file), not on an action")
                if len(files) > 1:
                    raise ValueError("buttons with several files: an album has no keyboard, send one file")
                if not files and not text.strip():
                    raise ValueError("buttons need a text or a file to hang on")
                buttons = parse_buttons(spec["buttons"])
        except Exception:
            hub.log_error(f"outbox unparseable {path.name}")
            path.rename(path.with_suffix(".json.failed"))
            continue

        if hub.retry_after.get(path.name, 0) > asyncio.get_running_loop().time():
            continue  # FloodWait itself told us when it's OK, wait exactly that long

        # Topic threading differs by transport: Bot API has a separate thread id, while
        # telethon threads a message into a topic through its reply target. So for
        # telethon a topic with no explicit reply becomes the reply target.
        is_bot = isinstance(client, BotApi)
        topic = spec.get("topic")
        reply_to = spec.get("reply_to")

        def reply_and_topic(first: bool):
            # Bot API: reply only on the first album, thread id on every send.
            # telethon: fold topic into reply_to; later albums thread via the topic.
            if is_bot:
                return {"reply_to": reply_to if first else None, "topic": topic}
            return {"reply_to": (reply_to if first else None) or topic}

        # Passed only when present: the telethon client has no such parameter, and
        # validation above already refused buttons outside bot mode.
        keyboard = {"buttons": buttons} if buttons else {}
        if buttons:
            try:
                stage_buttons(hub, path.name, buttons)
            except OSError:
                # Nothing was sent: the job stays queued and is retried like a send failure.
                hub.log_once(f"outbox-stuck:{path.name}", f"outbox {path.name}: cannot record its buttons")
                continue
            await hub.buttons_lock.acquire()
        try:
            if spec.get("delete_id"):
                await client.delete_messages(chat.id, [spec["delete_id"]])
                path.rename(path.with_suffix(f".json.deleted_{spec['delete_id']}"))
                sent_id = None
            elif spec.get("pin_id"):
                # Silent: a pin that pings every member is rarely what an agent wants.
                await client.pin_message(chat.id, spec["pin_id"], notify=False)
                path.rename(path.with_suffix(f".json.pinned_{spec['pin_id']}"))
                sent_id = None
            elif spec.get("unpin_id"):
                await client.unpin_message(chat.id, spec["unpin_id"])
                path.rename(path.with_suffix(f".json.unpinned_{spec['unpin_id']}"))
                sent_id = None
            elif spec.get("react_id"):
                await set_reaction(client, chat.id, spec["react_id"], spec.get("reaction") or "")
                path.rename(path.with_suffix(f".json.reacted_{spec['react_id']}"))
                sent_id = None
            elif spec.get("forward_id"):
                src = hub.by_alias[spec["from"]]  # existence checked above
                sent = await client.forward_messages(chat.id, [spec["forward_id"]], src.id)
                path.rename(path.with_suffix(f".json.forwarded_{spec['forward_id']}"))
                # Bot mode never re-receives its own forward through getUpdates, so unless
                # we log it here the forward leaves no trace in the chat history and the
                # duplicate-handled check goes blind. Userbot re-polls its own forward and
                # renders it with a <fwd:...> marker, so it needs nothing here.
                if isinstance(client, BotApi):
                    first = sent[0] if isinstance(sent, list) else sent
                    fid = getattr(first, "id", None) or spec["forward_id"]
                    hub.append_log(chat, f"--- id={fid} chat={chat.alias} {_now()}UTC bot [OWN] "
                                         f"<fwd:{src.alias} id={spec['forward_id']}>")
                sent_id = None  # logged above (bot) / re-polled (userbot); skip generic echo
            elif spec.get("edit_id"):
                await client.edit_message(chat.id, spec["edit_id"], text)
                path.rename(path.with_suffix(f".json.edited_{spec['edit_id']}"))
                sent_id = None
            elif files:
                # One job may need several homogeneous albums (a Telegram constraint,
                # not ours; bot mode is always one group). Caption and reply ride on
                # the first. A retry after a failure BETWEEN albums re-sends the first
                # (duplicate): accepted for userbot mixed jobs, the alternative is
                # never delivering at all. Bot mode sends one group, so no such gap.
                sent_id = None
                for i, group in enumerate(album_groups(files, client)):
                    sent = await client.send_file(
                        chat.id, group,
                        caption=(text or None) if i == 0 else None,
                        **reply_and_topic(i == 0), **keyboard,
                    )
                    first = sent[0] if isinstance(sent, list) else sent
                    if sent_id is None:
                        sent_id = first.id
                if buttons:
                    remember_buttons(hub, chat, sent_id, buttons)
                path.rename(path.with_suffix(f".json.sent_{sent_id}"))
            else:
                sent = await client.send_message(chat.id, text, **reply_and_topic(True), **keyboard)
                if buttons:
                    remember_buttons(hub, chat, sent.id, buttons)
                path.rename(path.with_suffix(f".json.sent_{sent.id}"))
                sent_id = sent.id
            # Bot API never echoes the bot's own sends back through getUpdates, so
            # without this the log carries no evidence a reply already went out and
            # the skill's duplicate-reply check is blind. Userbot mode skips this:
            # its own echo arrives through polling and would double-log.
            if sent_id is not None and isinstance(client, BotApi):
                marks = f" <buttons:{sum(len(r) for r in buttons)}>" if buttons else ""
                if buttons:
                    flush_buttons(hub)
                hub.append_log(chat, f"--- id={sent_id} chat={chat.alias} {_now()}UTC bot [OWN]{marks}\n"
                                     + quote_body(text))
            hub.retry_after.pop(path.name, None)
            hub.logged.discard(f"outbox-stuck:{path.name}")
            hub.logged.discard(f"outbox-flood:{path.name}")
        except FloodError as e:
            # FloodWait, SlowModeWait, FloodPremiumWait all have .seconds, and all
            # are TRANSIENT. Catching only FloodWaitError would mean: a chat with
            # slow mode -> a legitimate reply gets marked .failed forever.
            wait = getattr(e, "seconds", 60)
            hub.retry_after[path.name] = asyncio.get_running_loop().time() + wait
            hub.log_once(f"outbox-flood:{path.name}", f"outbox {path.name}: waiting {wait}s")
        except Exception:
            # Retry EVERYTHING that didn't go through. A job is never buried based
            # on Telegram's response: the "permanent error / transient error"
            # classification was tried and failed five times in a row:
            # PeerFloodError inherits BadRequestError, SlowModeWait inherits
            # FloodError, ServerError inherits RPCError. Every base class contains
            # an exception, and the cost of a miss is a silently discarded reply to
            # a customer. A hopeless job just sits in the outbox, complains once,
            # and waits to be noticed. That's cheap. A lost message is not.
            hub.log_once(f"outbox-stuck:{path.name}", f"outbox {path.name}: not going out")
        finally:
            if buttons and hub.buttons_lock.locked():
                hub.buttons_lock.release()


async def outbox_loop(hub: Hub, client: TelegramClient) -> None:
    """A separate task, not a step of the main loop.

    Otherwise a long transcription inside poll_loop would delay replies for its
    entire duration: the subprocess frees up the event loop, but there would be
    nobody around to run the outbox.
    """
    while True:
        try:
            await process_outbox(hub, client)
        except Exception:
            hub.log_error("outbox loop")
        await asyncio.sleep(OUTBOX_EVERY)


def load_chats(path: Path) -> list[Chat]:
    try:
        raw = yaml.safe_load(path.read_text())
        chats = [Chat(c) for c in raw["chats"]]
    # yaml.YAMLError included: an indentation slip in the ONE file every recipient
    # edits by hand must produce this friendly exit, not a crash-loop under launchd
    # with a raw traceback in poller.out while errors.log stays innocently empty.
    except (KeyError, ValueError, TypeError, yaml.YAMLError) as e:
        # A pasted "Id: -100123..." label or stray text lands here; a raw traceback in
        # poller.out would be the recipient's first (and worst) error experience.
        sys.exit(f"chats.yaml: bad chat entry ({e}). Each chat needs alias and a bare "
                 f"numeric id, e.g.  - alias: work\\n    id: -1001234567890")
    if not chats:
        sys.exit("config is empty: no chats")
    for c in chats:
        if not ALIAS_OK.match(c.alias):
            sys.exit(f"alias {c.alias!r}: only [a-z0-9_-], it becomes a path for the log and media")
    for field in ("alias", "id"):
        seen = [getattr(c, field) for c in chats]
        dupes = {x for x in seen if seen.count(x) > 1}
        if dupes:
            sys.exit(f"duplicate {field} in config: {dupes}")
    return chats


def make_client() -> TelegramClient:
    load_dotenv(ENV_FILE)
    return TelegramClient(
        os.environ["TG_SESSION_PATH"], int(os.environ["TG_API_ID"]), os.environ["TG_API_HASH"]
    )


def mode() -> str:
    """userbot (personal account via telethon) or bot (plain Bot API, token only)."""
    return (os.environ.get("MODE") or "userbot").strip().lower()


# --- Bot API transport (MODE=bot) ---------------------------------------------------
# Plain HTTPS to api.telegram.org, stdlib urllib only. Deliberately NOT telethon: an
# MTProto client is an "application" and demands api_id/api_hash even for a bot,
# which is one setup step too many for a handoff. Bot API needs the token, period.

API_BASE = "https://api.telegram.org"


class BotApiError(Exception):
    """Telegram said no (non-flood). Kept generic: the outbox never buries a job on
    the server's verdict, so granular classification would buy nothing."""


def _multipart(fields: dict, files: dict[str, Path]) -> tuple[bytes, str]:
    boundary = "tg-assistant-" + os.urandom(12).hex()
    out = bytearray()
    for k, v in fields.items():
        if v is None:
            continue
        out += f'--{boundary}\r\nContent-Disposition: form-data; name="{k}"\r\n\r\n{v}\r\n'.encode()
    for name, path in files.items():
        # Quote/CR/LF in a filename would break out of the Content-Disposition
        # attribute and forge extra MIME headers (reproduced in review). The file
        # content is untouched; only the display name is sanitized.
        safe = re.sub(r'["\r\n\\]', "_", path.name)
        out += (f'--{boundary}\r\nContent-Disposition: form-data; name="{name}"; '
                f'filename="{safe}"\r\nContent-Type: application/octet-stream\r\n\r\n').encode()
        out += path.read_bytes()
        out += b"\r\n"
    out += f"--{boundary}--\r\n".encode()
    return bytes(out), boundary


class BotApi:
    """Bot API client, signature-compatible with the telethon client exactly where
    process_outbox and render need it (send_message/send_file/edit_message/download).
    That compatibility is what lets both modes share the outbox and the log format."""

    def __init__(self, token: str):
        self._token = token

    async def call(self, method: str, *, http_timeout: int = 20,
                   files: dict[str, Path] | None = None, **params):
        loop = asyncio.get_running_loop()
        return await loop.run_in_executor(None, self._call_sync, method, http_timeout, files, params)

    async def call_text_with_markdown_fallback(self, method: str, **params):
        """sendMessage/editMessageText only: request Markdown formatting so
        `[text](url)` actually renders (fleet CLAUDE.md, 11.08 — confirmed live that
        bot-mode sends without parse_mode do not parse markup at all, and that this
        already broke the pre-existing amoCRM-lead-link convention in real sends).

        Telegram's legacy Markdown parser 400s the WHOLE call on ordinary prose that
        happens to contain an unescaped special character (a lone '_', an unmatched
        '*') — real chat text, not a hypothetical. process_outbox's own except
        Exception on this class of failure leaves the job stuck in the outbox
        retried every 5s forever ("a lost message is not [cheap]", same file, a few
        hundred lines down) — silent, permanent non-delivery, worse than the
        no-formatting status quo this is meant to fix. So: try Markdown first: retry
        the IDENTICAL call with parse_mode dropped only on that specific failure
        (Telegram's own wording is "can't parse entities: ..."), never on anything
        else — a real send failure (flood, network, unknown chat) must still surface
        exactly as it did before this method existed."""
        try:
            return await self.call(method, parse_mode="Markdown", **params)
        except BotApiError as e:
            if "can't parse entities" in str(e).lower():
                return await self.call(method, **params)
            raise

    def _call_sync(self, method: str, http_timeout: int, files: dict[str, Path] | None, params: dict):
        url = f"{API_BASE}/bot{self._token}/{method}"
        if files:
            body, boundary = _multipart(params, files)
            req = urllib.request.Request(url, data=body,
                headers={"Content-Type": f"multipart/form-data; boundary={boundary}"})
        else:
            req = urllib.request.Request(url, data=json.dumps(params).encode(),
                headers={"Content-Type": "application/json"})
        try:
            with urllib.request.urlopen(req, timeout=http_timeout) as r:
                payload = json.load(r)
        except urllib.error.HTTPError as e:
            # 5xx is Telegram having a moment, not a verdict on the request. Raise it
            # as OSError so it lands in TRANSIENT: the offset holds and the update is
            # redelivered, instead of the attachment being stamped download_failed
            # forever over a passing 502.
            if e.code >= 500:
                raise OSError(f"{method}: HTTP {e.code}") from None
            # 4xx still carries a JSON body with the reason; a 429 carries retry_after.
            try:
                payload = json.load(e)
            except Exception:
                raise BotApiError(f"{method}: HTTP {e.code}") from None
        if not payload.get("ok"):
            retry = (payload.get("parameters") or {}).get("retry_after")
            if retry:
                # Map to telethon's flood family so the outbox waits exactly as told
                # instead of hammering: one flood-handling path for both modes.
                raise FloodWaitError(request=None, capture=int(retry))
            raise BotApiError(f"{method}: {payload.get('description', '?')}")
        return payload["result"]

    async def download_file(self, file_id: str, dest_stem: str) -> str | None:
        info = await self.call("getFile", file_id=file_id)
        remote = info.get("file_path")
        if not remote:
            return None
        dest = f"{dest_stem}{Path(remote).suffix}"
        url = f"{API_BASE}/file/bot{self._token}/{remote}"

        def fetch() -> str:
            with urllib.request.urlopen(url, timeout=120) as r, open(dest, "wb") as f:
                shutil.copyfileobj(r, f)
            return dest

        return await asyncio.get_running_loop().run_in_executor(None, fetch)

    # --- the telethon-shaped surface used by process_outbox -------------------------

    async def send_message(self, chat_id: int, text: str, reply_to=None, topic=None, buttons=None):
        params = {"chat_id": chat_id, "text": text}
        if buttons:
            params["reply_markup"] = {"inline_keyboard": buttons}
        if topic:
            params["message_thread_id"] = topic
        if reply_to:
            params["reply_parameters"] = {"message_id": reply_to}
        r = await self.call_text_with_markdown_fallback("sendMessage", **params)
        return SimpleNamespace(id=r["message_id"])

    async def send_file(self, chat_id: int, files: list, caption=None, reply_to=None, topic=None,
                        buttons=None):
        """One HTTP call whatever the file count. A per-file loop would resend the
        already-delivered head of the list when a retry follows a mid-batch failure:
        outbound duplicates in a real chat. sendMediaGroup is atomic like telethon's
        album (Telegram caps it at 10; process_outbox enforces that locally)."""
        paths = [Path(f) for f in files]
        params = {"chat_id": chat_id}
        if topic:
            params["message_thread_id"] = topic
        if reply_to:
            params["reply_parameters"] = json.dumps({"message_id": reply_to})
        if len(paths) == 1:
            if caption:
                params["caption"] = caption
            if buttons:
                # multipart: nested values travel as JSON strings, like reply_parameters.
                params["reply_markup"] = json.dumps({"inline_keyboard": buttons})
            r = await self.call("sendDocument", files={"document": paths[0]}, **params)
            return SimpleNamespace(id=r["message_id"])
        media = [{"type": "document", "media": f"attach://f{i}"} for i in range(len(paths))]
        if caption:
            media[0]["caption"] = caption
        r = await self.call("sendMediaGroup", media=json.dumps(media),
                            files={f"f{i}": p for i, p in enumerate(paths)}, **params)
        return [SimpleNamespace(id=m["message_id"]) for m in r]

    async def edit_message(self, chat_id: int, message_id: int, text: str):
        await self.call_text_with_markdown_fallback("editMessageText", chat_id=chat_id,
                                                     message_id=message_id, text=text)

    async def delete_messages(self, chat_id: int, message_ids: list):
        # telethon-shaped name; Bot API deletes one at a time.
        for mid in message_ids:
            await self.call("deleteMessage", chat_id=chat_id, message_id=mid)

    async def pin_message(self, chat_id: int, message, notify: bool = False):
        # telethon's notify=False -> Bot API disable_notification=True (silent pin).
        await self.call("pinChatMessage", chat_id=chat_id, message_id=message,
                        disable_notification=not notify)

    async def unpin_message(self, chat_id: int, message):
        await self.call("unpinChatMessage", chat_id=chat_id, message_id=message)

    async def forward_messages(self, chat_id: int, messages: list, from_peer: int):
        # telethon-shaped (plural, from_peer); Bot API forwards one at a time.
        r = await self.call("forwardMessage", chat_id=chat_id, from_chat_id=from_peer,
                            message_id=messages[0])
        return SimpleNamespace(id=r["message_id"])

    async def set_reaction(self, chat_id: int, message_id: int, emoji: str):
        # Empty emoji clears the bot's reaction; otherwise a single emoji reaction.
        reaction = [{"type": "emoji", "emoji": emoji}] if emoji else []
        await self.call("setMessageReaction", chat_id=chat_id, message_id=message_id,
                        reaction=reaction)


def _action_stub(kind: str):
    """render() prints type(action).__name__ minus the MessageAction prefix; make a
    throwaway type whose name encodes the Bot API service event the same way."""
    return type(f"MessageAction{kind}", (), {})()


_BOT_ACTIONS = ("new_chat_members", "left_chat_member", "pinned_message",
                "new_chat_title", "new_chat_photo", "group_chat_created")


class BotApiMessage:
    """Bot API message JSON reshaped into the telethon fields render() reads.

    One adapter instead of a second render: the log format, quoting, voice/video
    pipeline and all their tests stay shared between modes.
    """

    def __init__(self, msg: dict, api: BotApi):
        self._api = api
        self.id = msg["message_id"]
        self.text = msg.get("text") or msg.get("caption") or ""
        sender = msg.get("from") or {}
        self.sender_id = sender.get("id")
        self.sender_name = " ".join(
            p for p in (sender.get("first_name"), sender.get("last_name")) if p)
        reply = msg.get("reply_to_message")
        self.reply_to_msg_id = reply and reply["message_id"]
        pinned = msg.get("pinned_message")
        if pinned and not self.reply_to_msg_id:
            # A pin service message names its target here; surface it as the reply
            # target so render logs WHICH message was pinned, like the userbot does.
            self.reply_to_msg_id = pinned.get("message_id")
        # Forum topic id (None outside a forum / in General). For the topic-creation
        # message the thread id equals its own message_id, so render's id->name cache
        # keys the same way on both transports.
        self.topic_id = msg.get("message_thread_id")
        self.date = datetime.fromtimestamp(msg["date"], tz=timezone.utc)

        voice, audio = msg.get("voice"), msg.get("audio")
        video, vnote, doc = msg.get("video"), msg.get("video_note"), msg.get("document")
        photo = msg.get("photo")  # list of sizes; the largest is last
        self.voice, self.audio = bool(voice), bool(audio)
        mime = (doc or video or {}).get("mime_type", "") or ""
        self.video = bool(video or vnote or mime.startswith("video/"))
        blob = (voice or audio or video or vnote or doc or msg.get("animation")
                or msg.get("sticker") or (photo and photo[-1]))
        self._file_id = blob and blob.get("file_id")
        self.media = bool(blob)
        if not blob and any(k in msg for k in ("poll", "location", "contact", "venue", "dice")):
            # No file to fetch, but the message is not empty either: media=True with no
            # file_id routes render() to <media:nothing_to_download>, same as the
            # userbot path for polls and locations. Silence here would log a poll as a
            # blank record and the fact of it would evaporate.
            self.media = True
            poll = msg.get("poll")
            if poll and not self.text:
                self.text = poll.get("question") or ""
        duration = (voice or audio or video or vnote or {}).get("duration")
        self.file = SimpleNamespace(duration=duration, mime_type=mime) if blob else None

        origin = msg.get("forward_origin")
        if origin:
            user = origin.get("sender_user") or {}
            name = (" ".join(p for p in (user.get("first_name"), user.get("last_name")) if p)
                    or origin.get("sender_user_name")
                    or (origin.get("chat") or origin.get("sender_chat") or {}).get("title"))
            when = origin.get("date")
            self.forward = SimpleNamespace(
                from_name=name or "hidden", sender=None,
                date=datetime.fromtimestamp(when, tz=timezone.utc) if when else None)
        else:
            self.forward = None

        ftc = msg.get("forum_topic_created") or msg.get("forum_topic_edited")
        if ftc:
            self.action = _action_stub("TopicCreate")
            self.action.title = ftc.get("name")  # render caches topic id -> title
        else:
            found = next((a for a in _BOT_ACTIONS if a in msg), None)
            self.action = _action_stub("".join(w.capitalize() for w in found.split("_"))) if found else None

    async def download_media(self, file: str) -> str | None:
        if not self._file_id:
            return None
        return await self._api.download_file(self._file_id, file)


def _offset_file(hub: Hub) -> Path:
    # Keyed by bot id: after a token rotation the old bot's offset would otherwise be
    # fed to the new bot, silently confirming (discarding) its queued updates.
    return hub.state / f"botapi.{hub.self_id}.offset"


def _read_offset(hub: Hub) -> int:
    try:
        return int(_offset_file(hub).read_text().strip() or 0)
    except FileNotFoundError:
        return 0


def _write_offset(hub: Hub, value: int) -> None:
    """Same atomic discipline as chat cursors: tmp + fsync + replace + dir fsync."""
    target = _offset_file(hub)
    tmp = target.with_suffix(".tmp")
    with tmp.open("w") as f:
        f.write(str(value))
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, target)
    # Directory fsync: without it the new entry may not survive a power loss and a
    # stale offset would replay updates (duplication, not loss, but avoidable).
    fd = os.open(hub.state, os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def _buttons_file(hub: Hub, chat: Chat, message_id: int) -> Path:
    return hub.state / "buttons" / f"{chat.id}.{message_id}.json"


def _write_synced(path: Path, text: str) -> None:
    with path.open("w") as f:
        f.write(text)
        f.flush()
        os.fsync(f.fileno())


def stage_buttons(hub: Hub, job: str, buttons: list[list[dict]]) -> Path:
    """Write the callback data of a job to disk BEFORE the send.

    Telegram does not promise that the data in a callback_query matches a button on
    the message it names: a modified client can send any string. The press record
    carries the data only when this hub sent exactly that data under exactly that
    message, so the record of what was sent must not be losable. Written first, a
    full disk fails the job before anything reaches the chat. After the send the
    file only has to be renamed to its message id, and everything that rename needs
    is on disk: this file and the delivered job `<job>.sent_<id>` (flush_buttons).
    """
    folder = hub.state / "buttons"
    folder.mkdir(exist_ok=True)
    staged = folder / f"pending.{job}"
    _write_synced(staged, json.dumps(sorted({b["callback_data"] for row in buttons for b in row})))
    return staged


def remember_buttons(hub: Hub, chat: Chat, message_id: int, buttons: list[list[dict]]) -> None:
    """Bind sent callback data to the message id Telegram returned.

    Memory first, so presses verify at once. Then the binding is written under its
    own message id right away, independently of the outbox job's rename: if that
    rename fails the job is sent again as a second message, and the staged file will
    follow the second one, so the first must already have its own record. Should
    this write fail too, the staged file still covers the delivered job (flush_buttons).
    """
    data = {b["callback_data"] for row in buttons for b in row}
    hub.buttons_mem[(chat.id, message_id)] = data
    target = _buttons_file(hub, chat, message_id)
    try:
        tmp = target.with_suffix(".tmp")
        _write_synced(tmp, json.dumps(sorted(data)))
        os.replace(tmp, target)
    except OSError:
        hub.log_once(f"buttons-unsaved:{chat.id}.{message_id}",
                     f"buttons of {chat.alias} id={message_id} not stored directly, the staged copy will follow")


def flush_buttons(hub: Hub) -> None:
    """Bind every staged file whose job has been delivered to that job's message id.

    Works from disk alone, so it also finishes what a previous process left behind
    (rename failed, or the process died between the send and the rename). A staged
    file whose job is still queued waits; one whose job is gone is dropped.
    """
    folder = hub.state / "buttons"
    for staged in sorted(folder.glob("pending.*")) if folder.is_dir() else []:
        job = staged.name[len("pending."):]
        try:
            if (hub.outbox / job).exists():
                continue  # not sent yet
            ids = []
            for done in hub.outbox.iterdir():
                head, sep, tail = done.name.rpartition(".sent_")
                if sep and head == job and tail.isdigit():
                    ids.append((int(tail), done))
            if not ids:
                staged.unlink()
                continue
            # Outbox names are unique per job; should one ever repeat, the newest
            # message (ids only grow within a chat) is the one this file belongs to.
            message_id, done = max(ids)
            chat = hub.by_alias.get(json.loads(done.read_text()).get("chat"))
            if chat is None:
                staged.unlink()
                continue
            os.replace(staged, _buttons_file(hub, chat, message_id))
            hub.logged.discard(f"buttons-unsaved:{job}")
        except (OSError, ValueError, AttributeError):
            hub.log_once(f"buttons-unsaved:{job}", f"buttons of outbox job {job} not bound to their message yet, retrying")


async def sent_buttons(hub: Hub, chat: Chat, message_id: int) -> set[str]:
    """Callback data this hub sent under that message; empty when it sent none.

    A missing file is an answer (no buttons were sent there). Any other read error is
    retried briefly: one blip must not turn a legitimate decision into `unverified`.
    A file that stays unreadable is logged and treated as no buttons, because holding
    the update offset on it would stop monitoring for every chat.
    """
    known = hub.buttons_mem.get((chat.id, message_id))
    if known is not None:
        return known
    for attempt in range(3):
        try:
            return set(json.loads(_buttons_file(hub, chat, message_id).read_text()))
        except FileNotFoundError:
            return set()
        except (OSError, ValueError, TypeError):
            if attempt == 2:
                hub.log_error(f"buttons of {chat.alias} id={message_id} unreadable: press recorded as unverified")
            else:
                await asyncio.sleep(0.2)
    return set()


QUERY_ID = re.compile(r"[A-Za-z0-9_-]{1,64}")


async def press_line(hub: Hub, chat: Chat, q: dict) -> str | None:
    """Service line for one button press, or None when the update names no message.

    Everything here is external data on an UNFENCED line: the name goes through the
    same SERVICE_CHARS strip as a message author, ids through int(), and the data is
    printed only when this hub itself sent a button with exactly that data under
    exactly that message. Anything else is still recorded (the fact of the press
    matters) as `<button:unverified>`. A display name is not an identity: two accounts
    may share one, so the numeric sender id rides along as <uid:N>.
    """
    msg = q.get("message") or {}
    card = msg.get("message_id")
    if isinstance(card, bool) or not isinstance(card, int):
        return None  # inline-mode press or a message too old for Telegram to attach
    who = q.get("from") or {}
    uid = who.get("id")
    if isinstance(uid, bool) or not isinstance(uid, int):
        uid = 0
    name = " ".join(str(p) for p in (who.get("first_name"), who.get("last_name")) if p)
    name = SERVICE_CHARS.sub("", " ".join(name.split()))[:64] or str(uid or "?")
    marks = [f"<uid:{uid}>"]
    topic = msg.get("message_thread_id")
    if isinstance(topic, int) and not isinstance(topic, bool):
        title = hub.topics.get(topic)
        marks.append(f"<topic:{topic}{(' ' + title) if title else ''}>")
    if uid == hub.self_id:
        marks.append("[OWN]")
    if who.get("is_bot"):
        marks.append("[BOT]")
    data = q.get("data")
    ok = (isinstance(data, str) and BUTTON_DATA.fullmatch(data)
          and data in await sent_buttons(hub, chat, card))
    marks.append(f"<button:{data if ok else 'unverified'}>")
    # The id is an opaque string by Telegram's contract. Keep it when it is already
    # line-safe; otherwise a digest, so two different ids never collapse into one.
    qid = str(q.get("id") or "")
    if not QUERY_ID.fullmatch(qid):
        qid = "h" + hashlib.sha256(qid.encode()).hexdigest()[:32]
    marks.append(f"<query:{qid}>")
    return f"--- press id={card} chat={chat.alias} {_now()}UTC {name} " + " ".join(marks)


async def record_press(hub: Hub, api: BotApi, by_id: dict, q) -> None:
    """Write a press into the chat log, then tell Telegram it was received.

    Reading the update sits inside the guard: a shape this code chokes on must not
    escape before the offset advances, or the same poison update would be replayed
    forever and monitoring would die for every chat. The log write sits outside it:
    a failed write stays retryable through redelivery. The answer only stops the
    spinner on the presser's button, so its failure is ignored (a query older than a
    few minutes cannot be answered at all).
    """
    chat = line = qid = None
    # A send with buttons holds this lock from before the request until what it sent is
    # registered. Without it a press that arrives while sendMessage is still in flight
    # would be judged against a registry that does not have its message yet.
    async with hub.buttons_lock:
        try:
            qid = q.get("id")
            chat = by_id.get(q["message"]["chat"]["id"])
            line = await press_line(hub, chat, q) if chat else None
        except Exception:
            hub.log_error("press: unreadable callback_query")
    if line:
        hub.append_log(chat, line)
    with suppress(Exception):
        await api.call("answerCallbackQuery", callback_query_id=qid,
                       **({"text": "✓"} if line else {}))


async def run_bot(hub: Hub, api: BotApi) -> None:
    """MODE=bot main loop: getUpdates long polling.

    The update offset IS a cursor with redelivery: Telegram re-sends anything past the
    confirmed offset, so the userbot's log-then-cursor guarantee holds here too
    (at-least-once, order preserved). What bots do NOT have is history: messages sent
    while nothing polled for >24h are dropped by Telegram, and there is no backfill.

    A message from a chat missing in chats.yaml is logged once with its id: that IS
    the chat-id discovery flow (send a message, read the id from errors.log), no
    third-party id bots needed.
    """
    loop = asyncio.get_running_loop()
    offset = _read_offset(hub)
    by_id = {c.id: c for c in hub.chats}
    hub.last_ok = loop.time()
    while True:
        try:
            updates = await api.call("getUpdates", http_timeout=60, offset=offset + 1,
                                     timeout=50, allowed_updates=["message", "callback_query"])
            hub.last_ok = loop.time()
            hub.logged.discard("botapi-poll")
            hub.logged.discard("botapi-transient")
        except FloodError as e:
            # Telegram told us exactly when to come back. Polling every 5s anyway
            # would prolong the ban. The answer is also proof Telegram is alive, so
            # feed the watchdog rather than let it suicide mid-flood.
            hub.last_ok = loop.time()
            await asyncio.sleep(getattr(e, "seconds", 60))
            continue
        except Exception:
            hub.log_once("botapi-poll", "getUpdates failing")
            if loop.time() - hub.last_ok > STALE_AFTER:
                hub.log_error(f"stuck: no successful Telegram response for {STALE_AFTER}s, exiting, launchd will restart")
                raise SystemExit(1)
            await asyncio.sleep(5)
            continue

        try:
            for u in updates:
                msg = u.get("message")
                if msg:
                    chat_info = msg.get("chat") or {}
                    chat = by_id.get(chat_info.get("id"))
                    if chat is None:
                        hub.log_once(
                            f"botapi-chat:{chat_info.get('id')}",
                            f"message from unconfigured chat id={chat_info.get('id')} "
                            f"title={chat_info.get('title') or chat_info.get('username')!r}; "
                            f"add it to chats.yaml to monitor it")
                    else:
                        # Adapter construction sits INSIDE the guard: an update shape
                        # the adapter chokes on would otherwise crash before the offset
                        # advances, and launchd would replay the same poison update
                        # forever - a crash loop that kills monitoring for every chat.
                        try:
                            m = BotApiMessage(msg, api)
                            if m.sender_id and m.sender_name:
                                # Names arrive inline with every update; prefill the
                                # cache with the same sanitization get_entity gets.
                                hub.names[m.sender_id] = SERVICE_CHARS.sub(
                                    "", " ".join(m.sender_name.split()))[:64]
                            line = await render(hub, api, chat, m)
                        except TRANSIENT:
                            # Connection blip, not a bad message: handled below, the
                            # offset stays put and Telegram redelivers.
                            raise
                        except Exception:
                            mid = msg.get("message_id", "?")
                            hub.log_error(f"render {chat.alias} id={mid}")
                            line = f"--- id={mid} chat={chat.alias} <render_failed: see errors.log>"
                        hub.append_log(chat, line)
                press = u.get("callback_query")
                if press:
                    await record_press(hub, api, by_id, press)
                # Log first, then confirm the offset: a crash in between replays one
                # update instead of losing it. Same trade as the userbot cursor.
                offset = u["update_id"]
                _write_offset(hub, offset)
        except TRANSIENT:
            # A blip mid-batch (media download died with the connection). Everything
            # before the failed update is already confirmed; the rest is redelivered
            # from the held offset. Crashing here instead would cost a full process
            # restart per hiccup: the userbot path just skips a tick, so do we.
            hub.log_once("botapi-transient", "transient error mid-batch; waiting for redelivery")
            await asyncio.sleep(5)


async def run_userbot(hub: Hub, client: TelegramClient) -> None:
    await asyncio.gather(poll_loop(hub, client), outbox_loop(hub, client))


async def list_dialogs() -> None:
    if mode() == "bot":
        sys.exit("--list-dialogs is userbot-only. In bot mode: start the poller, send a "
                 "message in the target chat, and read its id from var/errors.log.")
    client = make_client()
    await client.start()
    try:
        async for d in client.iter_dialogs():
            print(f"{d.entity.id}\t{d.name}")
    finally:
        await client.disconnect()


async def main(config: Path, base: Path) -> None:
    load_dotenv(ENV_FILE)  # ~/.tg-session/.env is the single config source
    hub = Hub(base, load_chats(config))
    if mode() == "bot":
        api = BotApi(os.environ["TG_BOT_TOKEN"])
        me = await api.call("getMe")
        hub.self_id = me["id"]
        client, runner_factory = api, (lambda: asyncio.gather(run_bot(hub, api), outbox_loop(hub, api)))
    else:
        client = make_client()
        await client.start()
        me = await client.get_me()
        hub.self_id = me.id  # tag our own echo with [OWN]; no need to hardcode the id
        runner_factory = lambda: asyncio.gather(run_userbot(hub, client))
    print(f"poller[{mode()}]: {len(hub.chats)} chats, dir={base}, self={hub.self_id}", flush=True)
    loop = asyncio.get_running_loop()
    runner = runner_factory()
    # SIGTERM (pkill) is a normal stop: cancel so transcribe has time to kill its
    # process group. Without this, the transcriber would outlive the poller: its
    # own process group, and `pkill -f poller.py` doesn't find it (its command
    # line shows transcribe.py).
    for sig in (signal.SIGTERM, signal.SIGINT):
        loop.add_signal_handler(sig, runner.cancel)
    try:
        await runner
    except asyncio.CancelledError:
        pass
    finally:
        for proc in list(hub.children):  # safety net in case anyone survived
            _killpg(proc)
            with suppress(Exception):
                await asyncio.wait_for(proc.wait(), timeout=5)
        if mode() != "bot":
            await client.disconnect()


if __name__ == "__main__":
    p = argparse.ArgumentParser(description="Multi-chat Telegram poller (userbot or bot)")
    p.add_argument("--config", type=Path, default=Path(__file__).parent / "chats.yaml")
    p.add_argument("--dir", type=Path, default=Path(os.environ.get("TG_HUB_DIR") or Path(__file__).parent / "var"))
    p.add_argument("--list-dialogs", action="store_true", help="print all dialog ids and exit")
    args = p.parse_args()
    if args.list_dialogs:
        asyncio.run(list_dialogs())
    else:
        asyncio.run(main(args.config, args.dir.expanduser()))
