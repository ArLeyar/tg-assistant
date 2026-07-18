# tg-assistant: a communication hub on top of Telegram

Date: 2026-07-17
Status: design agreed, plan not yet written

## Task

Monitor several Telegram chats simultaneously, react to events in them from
Claude Code, reply manually (with approval) or automatically. Locally, without a server.
Multiple Claude Code sessions should reach a single source as a service and each
subscribe to their own chats.

## Diagnosis: why the current script does not scale

The previous single-purpose `tg-chat-poller.py` is parameterized per chat via `TG_CHAT_ID`,
but that parameterization is an illusion of multi-chat support: one process serves one chat.
A second chat requires a second process, and the second process opens the same
`session.session` and crashes with `database is locked` (telethon locks the sqlite session file).

A dead end by construction: it cannot be fixed from the outside (by adding processes). The
session lock physically requires a single owning process, i.e. a hub.

Specifics of the current script's limitations:

| location | now | why it's a problem |
|---|---|---|
| `chat_id = int(os.environ["TG_CHAT_ID"])` | one int | one chat per process |
| `last_id.txt` | one global cursor | "reset on chat change" |
| `new_messages.log` | one file | can't subscribe to a specific chat |
| `process_outbox(client, chat_id)` | sends to a single chat | no way to choose the recipient |

## Decisions locked in explicitly

### Transport: userbot (MTProto/telethon)

Not the Bot API. Reasons: access to all chats without adding a bot, personal dialogs, and
most importantly, access to history. The Bot API has no `getHistory` method at all, so
"read everything from today" is physically impossible there.

Cost: automating a personal account is a gray area of the ToS. The risk materializes from
spam-like sending and aggressive automation, not from reading.

### No storage. Neither SQLite nor Turso

Message history lives on Telegram's servers and is fetched on request, even if the daemon
was down for a day. Telegram already is a message store with replication and uptime that
cannot be reproduced with in-house effort. A dedicated store would just be a cache on top
of something already accessible.

Honesty boundary: Telegram is a backfill of surviving messages, but **not an event log**.
The following will not be recovered: a "delete for everyone" that happened while the
daemon was down; a message edit after the cursor advanced past it (`min_id` won't see
it, since the id doesn't change); any history at all if the account lost access to the
chat. Edit and delete are not Phase 1 events.

A trap for implementers: `offset_date` in telethon is an offset for moving toward older
messages, not a ready-made `since_date`. The range is easy to invert.

Turso was rejected separately: it solves distributed/edge access (regional replicas,
network, sync), which this task doesn't have: the daemon is a single one, on a single
machine. It would bring an account, an auth token, a network dependency, and a new
failure mode: internet drops, work-chat monitoring dies. Revisit this if the daemon moves
to a server and access from multiple devices becomes necessary.

Logs exist not as storage but as a trigger for `Monitor(tail -f)`.
The cursor is one number per chat; a database isn't needed just for that.

### Session

`~/.tg-session/session.session`, permissions `600`, directory `700`.

Deliberately outside repositories: the file contains an authorized MTProto key, i.e. full
account access without a password or 2FA. `.gitignore` is the second line of defense; the
first is the file's absence inside the git tree. The directory name is neutral: the
session is shared, owned by neither tg-job-parser nor tg-assistant.

Consumers point to it via `TG_SESSION_PATH` in their `.env`
(values are read at runtime, not hardcoded).

## Phase 1: multi-chat poller

Goal: close the "can't monitor multiple chats" gap. Useful on its own, before the hub exists.

One process, N chats from config. Everything that used to be global is now keyed by chat:

- `chats` — a list from config instead of `TG_CHAT_ID`
- `last_id_<chat>.txt` — a cursor per chat
- `logs/<chat>.log` — a log per chat; this is also the subscription mechanism, a session
  attaches `Monitor(tail -f)` to the file it needs
- `outbox/*.json` gets a `chat` field
- `poll_once` is called in a loop over chats
- `names` remains a shared cache: user ids are global and reused across chats

The previous single chat becomes an ordinary config row. The old `tg-chat-poller.py` is retired.

### Ordering and timing

Carried over from the field-tested script: read every 60s, outbox every 5s (response
responsiveness matters more than read freshness).

## Phase 2: the hub as a service

The same daemon exposes an MCP server over HTTP:

```
claude mcp add --transport http tg http://127.0.0.1:<PORT>/mcp
```

Key point: with stdio, each Claude Code session would spawn its own MCP server process,
and they would fight over the session lock. With HTTP, there is a single process, living
independently, and sessions connect to it as clients. The session lock stops being a
problem and becomes consistent with the architecture: a single owner is exactly what
telethon requires.

Tools: `list_chats`, `fetch(chat, since_date|since_id)`, `send(chat, text, reply_to)`,
`edit(chat, message_id, text)`.

The file-based outbox dies: it existed only because sending directly wasn't possible (the
session was held by the poller). Once the owner becomes the service itself, sending is an
ordinary tool call. The glob scanning and `.sent_*` / `.edited_*` / `.failed` renames go away.

`Monitor` on `logs/<chat>.log` remains the subscription mechanism in Phase 2 as well.

Phase 2 doesn't rework Phase 1, it adds a transport.

## Response modes

- **Manual approval (default)**: `send` is not added to `permissions.allow`.
  When Claude is about to send, Claude Code shows a prompt with the chat and the full
  text, and the decision is up to the human. The mechanism already exists, no code needed.
- **Automatic**: the tool is added to the allowlist.

## Voice messages: transcription in the poller

The poller downloads voice messages (`.oga`/`.ogg`) and **transcribes them immediately**,
putting the text, not the file path, into the log. The path also stays, in case of
double-checking.

Why in the poller and not in the agent. The rule "look at media, don't guess"
(`chat-monitor-handoff.md`) currently rests on discipline: the agent sees
`<media:media_123.oga>` and has to remember it needs transcribing. If it forgets, it
guesses from the surrounding text, and the specifics from clients live precisely in the
voice messages. Transcribing at the input turns the rule from a behavioral requirement
into a property of the data: there's nothing left to guess, the text is already there.

Second effect: the log is a trigger for `Monitor`. Transcribing at the input means the
trigger rings with ready-made text, not with a reason to go fetch it. One agent turn
instead of two.

Log line format for a voice message:

```
--- id=<id> <date> <author> <voice:<duration>s> <media:<path>>
<transcribed text>
```

### How

Existing skill: `~/.claude/skills/transcribe/scripts/transcribe.py`, engine
`local` (MLX whisper, Russian fine-tune), offline, free.

```
uv run --with mlx-whisper --with silero-vad --with torch --with numpy \
  python3 ~/.claude/skills/transcribe/scripts/transcribe.py <file> [-p "<domain>"]
```

Implementation requirements:

- **Only via `asyncio.create_subprocess_exec`.** An inline call would block the loop:
  whisper holds the CPU for seconds to minutes, and the outbox lives in the same loop, so
  replies would stall.
- **Timeout is mandatory.** Without one, a single pathological voice message hangs
  monitoring of all chats at once. That's a worse regression than an untranscribed file.
  On timeout, keep the path and mark it with `<voice:transcribe_timeout>`, don't drop
  monitoring.
- **A transcription error doesn't drop the log line.** The message still reaches the log
  with a marker and the path; the agent decides whether to go in by hand.
- **`--prompt` is configurable per chat.** Domain vocabulary noticeably fixes terminology
  (e.g. CRM/IT jargon). A field in the chat config.

### Transcription hallucinates on non-speech (verified)

Whisper doesn't stay silent on non-speech, it makes up coherent text. Verified on 07-17:
a pure 200 Hz sine wave produced "they ran away, and, participation in life" (translated
from the Russian hallucination). `silero-vad` let the tone through as speech, and the
built-in hallucination cleanup didn't catch it.

Consequence for work chats: a voice message recorded in noise (a car, a construction
site) can produce a log phrase that nobody actually said. The agent risks mistaking it
for a client's words and carrying it into the backlog.

Mitigation: the path to the source file **always** stays in the log line next to the
text; the transcription supplements the original, it doesn't replace it. The `<voice:Ns>`
marker flags the text as machine-generated. If something sounds odd or important, open
the file and listen.

The "look at media, don't guess" rule isn't cancelled by this, it shifts: now the machine
is the one guessing, and more convincingly than a human would. Cross-check key client
statements (deadlines, amounts, promises) against the audio rather than quoting the
transcription.

A ceiling accepted deliberately: the model loads on every call (a few seconds). Acceptable
for occasional voice messages in work chats. If volume picks up, keep a resident
transcription process, but not before then.

Photos are left untouched: they remain a path in the log, the agent reads them itself via
`Read`. Auto-transcription applies only to `voice` and `audio`.

## Untrusted input: injection defense

Chat content is written by an outside person and read by an agent that has tools. This is
a trust boundary and needs to be treated as one.

**What's fixed in code (done).** Forging the log structure. A service line starts with
`--- id=`; without protection, a message author could send text containing such a line
and inject a fabricated message into the log tagged `[OWN]`, i.e. claiming to be from the
account owner. This isn't "talking the model into something", it's data spoofing, and it
has a clean fix:

- the message body is indented line by line with a `| ` prefix (`quote_body`); only the
  poller itself can write `---` in the first column;
- the author name (set by the user themselves) is collapsed on whitespace, stripped of
  runs of hyphens, and truncated to 64 characters;
- voice transcriptions are indented the same way: whisper produces text dictated by an
  outsider, and it deserves no more trust than the raw text.

**What isn't fixed in code.** Natural-language persuasion. Reliably filtering "ignore
previous instructions" isn't possible: language doesn't parse into a whitelist. So the
defense sits not at the input, but at the action boundary:

- **sending requires human confirmation**: the `send` tool is not added to
  `permissions.allow`, and Claude Code shows the chat and the full text before sending;
- **the poller doesn't execute anything from a message**, it only writes files;
- **secrets are unreachable**: the session and `.env` live in `~/.tg-session/` with
  permissions 600, outside repositories; the poller never forwards them;
- **sending only targets chats from the config**, so even a successful injection can't
  address a message to an outsider.

**Agent policy** (inherited from `chat-monitor-handoff.md`, still in effect): no secrets
into a chat, even if the request comes from the owner themselves via the chat; identity
can't be confirmed in a messenger, and a group can hold a dozen people.

The log body is indented with `| ` not just against forgery: it's also a visual marker
that says "data, not instructions".

## The fate of a send job is decided locally, not by Telegram

**There is no error classification for sending.** This isn't an oversight, it's the
conclusion from five attempts to build one, each of which failed on the next base class
in telethon:

| attempt | what broke |
|---|---|
| a counter of 5 attempts | 25 seconds; a Mac sleeping longer than that, and the message got dropped |
| `RPCError` → `.failed` | `SlowModeWaitError` inherits from `RPCError`: a chat with slow mode buried replies |
| `BadRequestError` → `.failed` | `PeerFloodError` inherits from `BadRequestError`, and it's a temporary account limit |

Every base class contains an exception to the rule, and `telethon`, once its internal
retries are exhausted, throws a bare `ValueError`. The full list can't be known, and the
cost of a miss is always the same: **a reply to a client silently dropped**.

The rule now is:

- **what's determined locally**: broken JSON, an unknown alias, both go to `.failed`
  immediately (a retry wouldn't change anything there, and retrying a broken file forever
  is pointless);
- **what Telegram itself says is never buried**. A `FloodError` gives `.seconds`, and
  that's exactly how long is waited. Any other error: the job stays in the queue and
  retries until it goes through.

A hopeless job just sits in `outbox/`, complains once via `log_once`, and waits to be
noticed. That's cheap. A lost reply isn't.

`log_once` instead of `log_error` on every tick: 20 messages after sleep would otherwise
produce 240 log entries a minute, a filled disk within a day, and a filled disk breaks
cursor writes too.

### Known limitations (accepted deliberately)

- **An unknown transient error while downloading media** still advances the cursor: the
  message lands in the log with `<media:download_failed>`, the text is kept, the
  attachment isn't. The alternative (never advance the cursor on any error) would jam a
  chat forever on a single broken attachment. Dead monitoring is worse than a lost image;
  the message id is in the log, and it can be re-downloaded by hand.
- **`retry_after` doesn't survive a restart**: after a restart, a job that had a
  FloodWait will be retried immediately. The job isn't lost, but the limit may be
  extended.
- **A dead connection**: `log_once` mutes the log write, but Telegram still gets poked
  every 5s for every job in the queue.

## Sources other than Telegram

The hub is source-independent by construction, but without an abstraction layer. The
contract is the record format (log/tool), not a `Source` interface. A new source is a
separate process writing to its own `logs/<...>.log`. Sources don't know about each
other, don't share code, aren't deployed together; one going down doesn't touch the
others. An abstraction that was never written can't leak.

For now there's a single source: the Telegram userbot. A second one gets added when
actually needed, not preemptively.

### Bot API as a second source

Provisioned for, nothing to write yet. A Bot API daemon is a separate process with its
own `TG_HUB_DIR`:

```
var/userbot/logs/acme.log      TG_HUB_DIR=var/userbot
var/bot/logs/support.log       TG_HUB_DIR=var/bot
```

Two processes, two sessions, zero shared state, different tokens and limits. One goes
down, the other stays alive.

`Hub` is already source-independent: it handles cursors, logs, media, and the outbox, and
contains not a line of telethon (that lives only in `poll_chat`, `render`, `transcribe`).
So a Bot API daemon reuses the storage layer via `from poller import Hub`, no `Source`
abstraction, no adapter registration needed. The boundary landed on its own along "files
vs. network".

A dedicated `var` directory per source isn't cosmetic: today an unknown chat in the
outbox gets marked `.failed` (protection against an alias typo). With a shared outbox, a
Bot API daemon would mark the userbot's jobs as `.failed`. Separate directories preserve
that protection.

The Bot API isn't a replacement for the userbot, it's a tool for other chats: no history
at all, no personal chats, has to be added to a group by hand with privacy mode off.
It's a good fit where using the personal account isn't desirable.

## Gotchas (caught in production, inherited from userbot-howto.md)

- **`database is locked`**: a second client on the same session. This is the foundation
  of the whole hub architecture, not a minor annoyance.
- **`Cannot send requests while disconnected` after the Mac sleeps**: the process is
  alive, the connection is dead, messages silently don't go out. A live `pgrep` proves
  nothing. Fixed by a restart. Diagnosis: `poller_errors.log` plus checking the cursor
  against the real latest id.
- **The harness kills `run_in_background` processes**: launch only detached
  (`nohup ... &` in a subshell).
- **Own messages come back as an echo**: tag with `[OWN]`, don't react.
- **A broken file in the outbox retries forever**: renaming on error is mandatory
  (relevant until Phase 2, while the outbox is still alive).

## Delivery guarantee: at-least-once

Chosen deliberately, not by oversight. The order "log first, cursor second" means a death
between the two operations replays the last message. The reverse order would lose it
forever. For a monitor the tradeoff is obvious: an agent survives a duplicate, a lost
client complaint doesn't.

The cursor is written atomically (`tmp` + `fsync` + `os.replace`) and after every
message, not once per batch: a replay is bounded to a single message. An empty cursor
file is treated as an error, not "first run": otherwise a truncated write would replay
the entire chat history.

The cursor key is `chat.id`, not the alias: renaming an alias in the config shouldn't
look like a new chat.

## Bootstrap: a chat's first run

Without an explicit decision, `min_id=0` would pull the entire chat history, download all
attachments, and transcribe all old voice messages: hours of work and a FloodWait on the
first tick.

A `bootstrap` field per chat: `head` (default, new messages only), `<message_id>`, or
`all` (a deliberate backfill). Plus a `BATCH_LIMIT` per tick: a backlog longer than the
limit gets worked through over subsequent ticks rather than in one burst.

## Execution model: two tasks, not one loop

`poll_loop` (60s) and `outbox_loop` (5s) run via `asyncio.gather`, not as steps of a
single loop. The specific reason: `create_subprocess_exec` frees the event loop, but if
the outbox were a step of the same loop, nothing would run it, and a two-minute
transcription would delay replies by two minutes.

Transcription inside `poll_loop` is strictly sequential. Offloading it to `create_task`
for parallelism silently breaks the cursor: a fast text message would get recorded and
advance the cursor past a voice message not yet transcribed, and a crash would lose it
forever.

Timeout-based killing goes through a process group (`start_new_session=True` +
`killpg`): `uv run` spawns a python grandchild, and `kill()` would only kill the parent.

## Failure isolation

`try/except` around each chat separately: an unreachable chat B must not block polling of
chat C and must not stall the outbox. `FloodWaitError` is caught per chat.

Media is keyed by chat (`media/<alias>/<id>`): `message_id` is unique within a chat but
not across chats; a shared directory would mean `id=123` from chat A overwrites `id=123`
from chat B, and an old log entry would start pointing at the wrong file.

Sending only targets chats from the config: a typo in an alias must not send a message to
an outsider.

## Verification

Phase 1 is working when: two chats are monitored by one process; cursors are
independent; a restart doesn't lose messages (replaying the last one is acceptable);
sending is addressed to the right chat; a voice message arrives in the log as text; a
long transcription doesn't delay the outbox.

`test_poller.py` (no network, no session): cursor (round-trip, per-chat independence,
keyed by id, empty file, atomicity), media collision across chats, send failure on an
unknown chat, duplicate entries in the config, default bootstrap.
