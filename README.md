# tg-assistant

A local Telegram monitoring hub for AI agents. One background process (the **poller**)
talks to Telegram and turns your chats into plain files: one append-only log per chat,
plus a file-based **outbox** for sending replies. An AI agent (Claude Code or similar)
subscribes to a chat by tailing its log, and replies by dropping a JSON file into the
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
Telegram  ──►  poller (one process, owns the session)
                 │  writes  var/logs/<alias>.log     (one line per message, voice/video transcribed)
                 │  reads   var/outbox/*.json         (send / reply / edit / files)
                 ▼
              AI agent session
                 tails a log to get woken on new messages
                 writes an outbox job to reply
```

- **Reading**: each chat has `var/logs/<alias>.log`. Voice messages are transcribed and
  video is split into frames plus an audio transcript, so the log carries content, not
  just a file path.
- **Replying**: write `{"chat": "<alias>", "text": "...", "reply_to": <id>}` into
  `var/outbox/`. The poller sends it from your account and marks the file delivered.
- **Manual vs automatic**: replies are drafted by the agent and, by default, require your
  approval before sending (the send step is simply not on the agent's allowlist). Add it
  to automate.

Delivery is **at-least-once**: after a crash the last message may repeat, but nothing is
lost. Deduplicate on `(chat, id)`.

## Install

Meant to be installed by an AI agent on macOS. See **[INSTALL.md](INSTALL.md)** for the
step-by-step an agent follows. Short version:

```bash
python3 install.py       # installs uv + deps, sets up config skeleton, links the skill
# fill ~/.tg-session/.env with your Telegram API credentials
uv run python3 login.py  # one-time, needs the SMS code (a human runs this)
python3 install.py       # re-run: generates the launchd service and starts it
```

Get `TG_API_ID` / `TG_API_HASH` from <https://my.telegram.org> (API development tools).

## The agent skill

`skills/tg/SKILL.md` is a Claude Code skill that teaches an agent how to read the logs,
subscribe, and reply safely. `install.py` symlinks it into `~/.claude/skills/tg`.

## Security

- The telethon session is **full account access** with no password and no 2FA. It lives
  in `~/.tg-session/` (dir `700`, files `600`), outside any git repo. Never commit it.
- `chats.yaml` (real chat ids) and `.env` are git-ignored. Only `chats.example.yaml` and
  `.env.example` are tracked.
- Everything from Telegram is **untrusted input**: the poller prefixes message bodies with
  `| ` so a sender cannot forge a log line, and it never executes anything from a message.
- Messages are sent **from your personal account**. People see you, not a bot.

## Requirements

- macOS (the service runs under launchd)
- `uv` (installed automatically if missing)
- `ffmpeg` (optional, only for video frame extraction: `brew install ffmpeg`)

## Design

`docs/superpowers/specs/2026-07-17-tg-hub-design.md` records the rationale: userbot vs Bot
API, why there is no database, the at-least-once trade-off, prompt-injection defense, and
error handling.

## License

MIT
