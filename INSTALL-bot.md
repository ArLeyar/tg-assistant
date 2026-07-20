# Install tg-assistant in bot mode (send this file to the recipient)

The easy path: a Telegram **bot** monitors your chat. One secret (the bot token), no
personal account, no phone login. The bot sees only messages sent **after** it joins,
and only in chats it is a member of. macOS only.

Give this whole file to your AI agent (Claude Code) and let it run the steps, or follow
them yourself. Only step 1 happens in Telegram; everything else is the agent's job.

No Claude Code yet? Install it first and sign in on first launch:

```bash
curl -fsSL https://claude.ai/install.sh | bash
```

## 1. Create the bot (2 minutes, in Telegram, human does this)

1. Open a chat with **@BotFather**.
2. Send `/newbot`, pick a name and a username. BotFather replies with a **token** like
   `123456789:AAExxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxx`. Keep it.
3. Send `/setprivacy` to @BotFather, choose your bot, select **Disable**. Required:
   with privacy on, the bot cannot see normal group messages.
4. Add the bot to the group you want monitored (group members -> add by `@username`).

## 2. First install pass

In the repo directory:

```bash
python3 install.py
```

If this fails with `xcrun: error: invalid active developer path`, the Mac has never
had Apple's command line tools: run `xcode-select --install`, click Install in the
dialog, then retry.

The script installs `uv` (fetched from astral.sh via their official install script, no
sudo) and dependencies, creates `~/.tg-session/.env` from the template, and installs
the `tg` skill into `~/.claude/skills/` with this repo's actual path baked in. It
prints "SETUP NOT COMPLETE" asking for the token: expected.

An `ffmpeg` warning disables video frames and video audio transcription; ignore it or
`brew install ffmpeg`.

## 3. Put in the token

Edit `~/.tg-session/.env`: make sure `MODE=bot` and paste the token:

```
MODE=bot
TG_BOT_TOKEN=<the BotFather token>
```

That is the entire configuration. No other credentials exist in bot mode.

## 4. Start and find the chat id

```bash
python3 install.py
```

This starts the service under launchd (`DONE ... mode=bot`). Now send any message in
the monitored group, then:

```bash
tail var/errors.log
```

You will see `message from unconfigured chat id=-100... title='...'; add it to
chats.yaml`. Copy that id into `chats.yaml` (bare number only):

```yaml
chats:
  - alias: support
    id: -1001234567890
    name: Support chat
```

(`alias` is a short `[a-z0-9_-]` name used for the log file and for replies. Remove
the example chats you don't need.)

Restart to pick up the config:

```bash
pkill -f poller.py
```

launchd revives it in ~30 seconds with the new config.

## 5. Verify

```bash
launchctl list | grep tg-hub     # PID and last exit code
tail -f var/logs/support.log     # send a message in the group; a line appears in seconds
tail var/errors.log              # must stay quiet; any problem lands here first
```

## 6. Optional: voice and video transcription

Without this, voice messages are logged with a file path but no text. To get
transcripts (offline, free, Apple Silicon), install the
[transcribe skill](https://github.com/ArLeyar/transcribe-skill):

```bash
curl -fsSL https://raw.githubusercontent.com/ArLeyar/transcribe-skill/main/install.sh | bash
```

The installer pulls in its own dependencies (ffmpeg, uv, the Whisper model). The poller
picks it up automatically on the next voice message: no restart needed.

## Using it from Claude Code

The installer links the `tg` skill into `~/.claude/skills/`. Ask Claude to watch or
reply in the chat: it reads `var/logs/<alias>.log` and drops reply jobs into
`var/outbox/`. Replies are sent **by the bot**, under its name.

## Limits of bot mode

- **No history.** Only messages sent after the bot joined and while the service polls.
  If the service is down for more than 24h, Telegram drops the queued updates.
- **Privacy must stay disabled**, or the bot stops seeing group messages.
- **Groups the bot is in only.** No private dialogs of other people, no channel posts,
  and message edits are not captured.
- **Attachments over 20 MB cannot be downloaded** (Bot API limit); they are logged as
  `<media:download_failed>`.
- **One consumer per token.** If anything else polls this bot's getUpdates (another
  script, another machine), Telegram serves only one of them and the poller logs
  `Conflict: terminated by other getUpdates request`. Give this hub its own bot.
- Full history and personal-account monitoring exist in userbot mode: see INSTALL.md.

## Managing the service

```bash
pkill -f poller.py                                              # restart (launchd revives it)
launchctl unload ~/Library/LaunchAgents/com.tg-hub.plist       # actually stop
launchctl load   ~/Library/LaunchAgents/com.tg-hub.plist       # start again
```

## Updating

Ask your agent to update the hub, or run:

```bash
python3 install.py --update
```

Pulls the latest code, refreshes dependencies and the skill, restarts the service.
Your token, chats.yaml and logs are untouched.

## Uninstall

```bash
launchctl unload ~/Library/LaunchAgents/com.tg-hub.plist
rm ~/Library/LaunchAgents/com.tg-hub.plist
rm -rf ~/.claude/skills/tg ~/.tg-session
# then delete the repo directory
```

Also revoke the token at @BotFather (`/revoke`) if the bot is retired.

## A note on file sending

Replies can attach local files (see the skill). The poller refuses to send anything
from credential directories (`.ssh`, `.tg-session`, etc.), but the real safety net is
that your agent asks you before sending. Keep it that way: do not put the send step on
an auto-approve list.
