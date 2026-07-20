# Install tg-assistant in bot mode (send this to the user)

This is the easy path: a Telegram **bot** monitors a chat. No personal account, no
phone login. The bot only sees messages sent **after** it joins, and only in chats it
is a member of. macOS only.

Give this whole file to your AI agent (Claude Code) and let it run the steps, or follow
them yourself.

## 1. Create the bot (2 minutes, in Telegram)

1. Open a chat with **@BotFather**.
2. Send `/newbot`, pick a name and a username. BotFather replies with a **token** that
   looks like `123456789:AAExxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxx`. Keep it.
3. Send `/setprivacy` to @BotFather, choose your bot, and select **Disable**. This is
   required: with privacy on, the bot cannot see normal group messages.

## 2. Get API credentials (2 minutes)

telethon needs an app id even for a bot:

1. Open <https://my.telegram.org>, log in, go to **API development tools**.
2. Create an app (any name). Copy **api_id** and **api_hash**.

## 3. Add the bot to the chat

Add your new bot to the group you want monitored. In a group, open members, add the bot
by its `@username`. (The bot cannot read messages from before it joined.)

## 4. Install

In the repo directory:

```bash
python3 install.py
```

It installs `uv` and dependencies, and creates `~/.tg-session/.env`. It will say
"SETUP NOT COMPLETE": that is expected.

## 5. Fill in the config

Edit `~/.tg-session/.env`:

```
MODE=bot
TG_API_ID=<api_id>
TG_API_HASH=<api_hash>
TG_BOT_TOKEN=<the BotFather token>
```

Then find the chat id. Add **@userinfobot** to the group (or forward a group message to
it) and it will tell you the group's id. Put it in `chats.yaml`:

```yaml
chats:
  - alias: support
    id: <the chat id>
    name: Support chat
```

(Alias is a short `[a-z0-9_-]` name used for the log file and for replies.)

## 6. Start it

```bash
python3 install.py
```

Now that the token and chat are set, this generates the launchd service and starts it.
It should print `DONE. The poller is running under launchd (mode=bot)`.

## Verify

```bash
launchctl list | grep tg-hub        # PID and last exit code
tail -f var/logs/support.log        # new messages appear here
```

Send a message in the group. Within a few seconds a line should appear in the log.

## Using it from Claude Code

The installer links the `tg` skill into `~/.claude/skills/`. In Claude Code, ask it to
watch or reply in the chat; it reads `var/logs/<alias>.log` and drops replies into
`var/outbox/`. The bot sends replies **as the bot**, not as you.

## Limits of bot mode

- **No history.** The bot sees only messages sent after it joined. To read older
  history you need userbot mode (see INSTALL.md).
- **Privacy must stay disabled**, or the bot stops seeing group messages.
- **Groups and channels the bot is in only.** No private dialogs of other people.

## Managing the service

```bash
pkill -f poller.py                                              # restart (launchd revives it)
launchctl unload ~/Library/LaunchAgents/com.tg-hub.plist       # actually stop
launchctl load   ~/Library/LaunchAgents/com.tg-hub.plist       # start again
```
