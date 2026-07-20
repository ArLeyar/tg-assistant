"""Multi-chat userbot poller: N chats in one process, one cursor and one log per chat,
automatic transcription of incoming voice messages.

Why a single process: telethon locks the session's sqlite file. A second client
crashes with `database is locked`, so "one process per chat" is not possible: a single
owner of the session serves all chats.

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
import json
import os
import re
import shutil
import signal
import sys
import traceback
from contextlib import suppress
from datetime import datetime, timezone
from pathlib import Path

import yaml
from dotenv import load_dotenv
from telethon import TelegramClient
from telethon.errors import FloodError

ENV_FILE = Path.home() / ".tg-session" / ".env"
TRANSCRIBE_TIMEOUT = 300  # sec; longer counts as stuck and gets killed

# Deps injected for the local transcribe skill (Apple MLX whisper). A custom script set
# via TG_TRANSCRIBE_SCRIPT declares its own deps (PEP 723 / shebang), so nothing is added.
_LOCAL_TRANSCRIBE = Path.home() / ".claude" / "skills" / "transcribe" / "scripts" / "transcribe.py"
_LOCAL_TRANSCRIBE_DEPS = ["--with", "mlx-whisper", "--with", "silero-vad", "--with", "torch", "--with", "numpy"]


def transcribe_script() -> tuple[Path | None, list[str]]:
    """(script, uv_deps) for voice transcription, resolved at call time (after .env load).

    Overridable via TG_TRANSCRIBE_SCRIPT so the poller works on any machine. Falls back to
    the local transcribe skill if present. If neither exists, transcription is skipped and
    the voice message is still logged with its path and marker: nothing is lost.
    """
    env = os.environ.get("TG_TRANSCRIBE_SCRIPT")
    if env:
        return Path(env), []
    return (_LOCAL_TRANSCRIBE, _LOCAL_TRANSCRIBE_DEPS) if _LOCAL_TRANSCRIBE.exists() else (None, [])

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
OUTBOX_KEYS = {"chat", "text", "reply_to", "edit_id", "files"}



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
        # Create logs empty right away: without the file `tail -f` fails with "No
        # such file", and subscribing to a new chat would silently wake nobody until
        # the first message.
        for c in chats:
            self.log_file(c).touch(exist_ok=True)
        self.names: dict[int, str] = {}
        self.self_id: int | None = None
        self.children: set = set()  # live transcriber processes, to be killed on stop
        self.skip_until: dict[int, float] = {}  # chat.id -> monotonic time when FloodWait ends
        self.retry_after: dict[str, float] = {}  # outbox file -> monotonic time to leave it alone until
        self.logged: set[str] = set()  # already complained about, don't repeat every 5s
        self.last_ok: float = 0.0  # monotonic time of the last successful Telegram response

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
            f.write(f"{_now()} {context}\n{traceback.format_exc()}\n")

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
    cmd = ["uv", "run", "--quiet", *deps, "python3", str(script),
           str(path), "-o", str(out_file)]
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


async def render(hub: Hub, client: TelegramClient, chat: Chat, m) -> str:
    who = await resolve_name(hub, client, m.sender_id)
    marks = []
    if m.reply_to_msg_id:
        marks.append(f"[reply_to={m.reply_to_msg_id}]")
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
            text = spec["text"]
            files = spec.get("files") or []
            if isinstance(files, str):
                files = [files]
            for f in files:
                if not Path(f).is_file():
                    raise ValueError(f"file not found: {f}")
            if files and spec.get("edit_id"):
                raise ValueError("edit_id and files are incompatible: an attachment cannot be added to an already-sent message")
        except Exception:
            hub.log_error(f"outbox unparseable {path.name}")
            path.rename(path.with_suffix(".json.failed"))
            continue

        if hub.retry_after.get(path.name, 0) > asyncio.get_running_loop().time():
            continue  # FloodWait itself told us when it's OK, wait exactly that long

        try:
            if spec.get("edit_id"):
                await client.edit_message(chat.id, spec["edit_id"], text)
                path.rename(path.with_suffix(f".json.edited_{spec['edit_id']}"))
            elif files:
                sent = await client.send_file(
                    chat.id, files, caption=text or None, reply_to=spec.get("reply_to")
                )
                first = sent[0] if isinstance(sent, list) else sent
                path.rename(path.with_suffix(f".json.sent_{first.id}"))
            else:
                sent = await client.send_message(chat.id, text, reply_to=spec.get("reply_to"))
                path.rename(path.with_suffix(f".json.sent_{sent.id}"))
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
    raw = yaml.safe_load(path.read_text())
    chats = [Chat(c) for c in raw["chats"]]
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
    """userbot (personal account, poll + history) or bot (@BotFather token, events only)."""
    return (os.environ.get("MODE") or "userbot").strip().lower()


async def start_client(client: TelegramClient) -> None:
    """Connect. A bot authorizes with its token; a userbot uses the login.py session."""
    if mode() == "bot":
        await client.start(bot_token=os.environ["TG_BOT_TOKEN"])
    else:
        await client.start()


async def ingest(hub: Hub, client: TelegramClient, chat: Chat, m) -> None:
    """Render one message and append it to the chat log (bot mode: no cursor).

    Unlike poll_chat, there is nothing to protect with a cursor here: the event is a
    live push, not a re-readable range. A parse failure logs a stub and moves on
    rather than re-raising, since a dropped event cannot be fetched again.
    """
    try:
        line = await render(hub, client, chat, m)
    except Exception:
        hub.log_error(f"render {chat.alias} id={getattr(m, 'id', '?')}")
        line = f"--- id={getattr(m, 'id', '?')} chat={chat.alias} <render_failed: see errors.log>"
    hub.append_log(chat, line)


async def list_dialogs() -> None:
    client = make_client()
    await start_client(client)
    try:
        async for d in client.iter_dialogs():
            print(f"{d.entity.id}\t{d.name}")
    finally:
        await client.disconnect()


async def run_userbot(hub: Hub, client: TelegramClient) -> None:
    await asyncio.gather(poll_loop(hub, client), outbox_loop(hub, client))


async def run_bot(hub: Hub, client: TelegramClient) -> None:
    """Bots have no getHistory: no cursor, no bootstrap, new messages only from now on.

    events.NewMessage pushes each message; the outbox loop stays exactly as in userbot
    mode (send/edit/send_file all work for bots). The bot must already be a member of
    each configured chat, with privacy mode disabled, or it sees nothing.
    """
    from telethon import events, utils

    # Map the resolved peer id back to the chat. A supergroup event carries the marked
    # -100 id, while the config gives the raw id, so match on the resolved form.
    by_peer: dict[int, Chat] = {}
    for c in hub.chats:
        try:
            ent = await client.get_entity(c.id)
            by_peer[utils.get_peer_id(ent)] = c
        except Exception:
            hub.log_error(f"bot: cannot resolve chat {c.alias} id={c.id} (is the bot a member?)")

    async def on_msg(event) -> None:
        chat = by_peer.get(event.chat_id)
        if chat is not None:
            await ingest(hub, client, chat, event.message)

    client.add_event_handler(on_msg, events.NewMessage())
    ob = asyncio.create_task(outbox_loop(hub, client))
    try:
        await client.run_until_disconnected()
    finally:
        ob.cancel()
        with suppress(asyncio.CancelledError):
            await ob


async def main(config: Path, base: Path) -> None:
    hub = Hub(base, load_chats(config))
    client = make_client()
    await start_client(client)
    try:
        me = await client.get_me()
        hub.self_id = me.id  # tag our own echo with [OWN]; no need to hardcode the id
        print(f"poller[{mode()}]: {len(hub.chats)} chats, dir={base}, self={me.id}", flush=True)
        loop = asyncio.get_running_loop()
        runner = asyncio.ensure_future(
            run_bot(hub, client) if mode() == "bot" else run_userbot(hub, client)
        )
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
        await client.disconnect()


if __name__ == "__main__":
    p = argparse.ArgumentParser(description="Multi-chat telethon poller")
    p.add_argument("--config", type=Path, default=Path(__file__).parent / "chats.yaml")
    p.add_argument("--dir", type=Path, default=Path(os.environ.get("TG_HUB_DIR") or Path(__file__).parent / "var"))
    p.add_argument("--list-dialogs", action="store_true", help="print all dialog ids and exit")
    args = p.parse_args()
    if args.list_dialogs:
        asyncio.run(list_dialogs())
    else:
        asyncio.run(main(args.config, args.dir.expanduser()))
