# tg-assistant

A local Telegram monitoring hub for AI agents. One background process (the **poller**)
talks to Telegram and turns your chats into plain files: one append-only log per chat,
plus a file-based **outbox** for sending replies. An AI agent (Claude Code or similar)
subscribes to a chat by waiting for its next message (`wait_message.py`), and replies by dropping a JSON file into the
outbox. No server, runs on your Mac.

Two modes:

| | **bot** (easiest) | **userbot** |
|---|---|---|
| Identity | a @BotFather bot | your personal account |
| Setup secrets | one token | api_id + api_hash + phone login |
| History | none (new messages only) | full, any chat |
| Replies appear from | the bot | you |
| Install guide | [INSTALL-bot.md](INSTALL-bot.md) | [INSTALL.md](INSTALL.md) |

## Why one process

telethon locks its sqlite session file. A second client on the same session crashes with
`database is locked`, so "one process per chat" is impossible. A single owner serves every
chat: the poller. Everything else talks to it through files, never through Telegram
directly, so the lock is never contested.

## How it works

```
Telegram  ──►  poller (one process, owns the connection)
                 │  writes  var/logs/<alias>.log     (one record per message, voice/video transcribed)
                 │  reads   var/outbox/*.json         (send / reply / edit / files)
                 ▼
              AI agent session
                 runs wait_message.py in the background: it exits on a new message
                 writes an outbox job to reply
```

- **Reading**: each chat has `var/logs/<alias>.log`. Voice messages are transcribed and
  video is split into frames plus an audio transcript, so the log carries content, not
  just a file path.
- **Waiting**: `python3 wait_message.py <alias>` blocks until somebody writes, prints the new
  records and the command for the next wait, and exits. An agent session runs it as a
  background command and is woken by the exit, so a quiet chat costs no model turns.
- **Replying**: write `{"chat": "<alias>", "text": "...", "reply_to": <id>}` into
  `var/outbox/`. The poller sends it (as the bot in bot mode, as you in userbot mode)
  and marks the file delivered.
- **Buttons (bot mode)**: a send may carry inline buttons (`"buttons": [[{"text": ..., "data": ...}]]`).
  A press is written to the chat log as its own `--- press id=<message>` record with who
  pressed and which button, so an agent can act on a tap the same way it acts on a reply.
- **Manual vs automatic**: replies are drafted by the agent and, by default, require your
  approval before sending (the send step is simply not on the agent's allowlist). Add it
  to automate.

Delivery is **at-least-once**: after a crash the last message may repeat, but nothing is
lost. Deduplicate on `(chat, id)`.

## Install

Meant to be installed by an AI agent on macOS. **Bot mode** (recommended,
one-token setup): follow **[INSTALL-bot.md](INSTALL-bot.md)**. Short version:

```bash
python3 install.py       # installs uv + deps, sets up config skeleton, installs the skill
# put the @BotFather token into ~/.tg-session/.env (MODE=bot is the default)
python3 install.py       # re-run: validates the token, starts the launchd service
# send a message in the chat, copy its id from var/errors.log into chats.yaml, pkill to restart
```

**Userbot mode** (full history, personal account): follow **[INSTALL.md](INSTALL.md)**;
it adds api_id/api_hash from <https://my.telegram.org> and a one-time phone login.

## The agent skill

`skills/tg/SKILL.md` is a Claude Code skill that teaches an agent how to read the logs,
subscribe, and reply safely. `install.py` installs a copy into `~/.claude/skills/tg`
with this repo's actual path substituted in.

## Security

- Secrets live in `~/.tg-session/` (dir `700`, files `600`), outside any git repo: the
  bot token in bot mode, or the telethon session (full account access, no password, no
  2FA) in userbot mode. Never commit either.
- `chats.yaml` (real chat ids) and `.env` are git-ignored. Only `chats.example.yaml` and
  `.env.example` are tracked.
- Everything from Telegram is **untrusted input**: the poller prefixes message bodies with
  `| ` so a sender cannot forge a log line, and it never executes anything from a message.
- The outbox **refuses to send credential files** (`.ssh`, `.tg-session`, `.env`,
  `*.session`), whoever asks.
- Replies are sent by the bot in bot mode, or from your personal account in userbot mode.

## Requirements

- macOS (the service runs under launchd)
- `uv` (installed automatically if missing)
- `ffmpeg` (optional, for video frames and video audio transcription: `brew install ffmpeg`)
- [transcribe skill](https://github.com/ArLeyar/transcribe-skill) (optional, for voice
  and video transcripts; one-line install, picked up automatically)

## Design

`docs/superpowers/specs/2026-07-17-tg-hub-design.md` records the rationale: userbot vs Bot
API, why there is no database, the at-least-once trade-off, prompt-injection defense, and
error handling.

## License

MIT
