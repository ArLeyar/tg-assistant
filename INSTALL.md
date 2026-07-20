# Installing tg-assistant (agent runbook)

This guide is written for an **AI agent** installing tg-assistant on **macOS** for a
non-technical user. Follow the steps in order. Most are non-interactive; exactly one step
(the login) needs a human to type an SMS code.

## What you need from the user first

Ask the user for their Telegram API credentials. They get them once, for free:

1. Open <https://my.telegram.org> and log in with their phone number.
2. Go to **API development tools**, create an app (any name).
3. Copy the **App api_id** and **App api_hash**.

You also need the user's **phone number** in international format (e.g. `+15551234567`).

Do not proceed until you have `api_id`, `api_hash`, and the phone number.

## Step 1: first install pass

From the repo directory:

```bash
python3 install.py
```

If this fails with `xcrun: error: invalid active developer path`, run
`xcode-select --install` first (fresh Macs lack Apple's command line tools).

This installs `uv` if missing (no sudo, fetched from astral.sh via their official
script), installs dependencies, creates `~/.tg-session/.env` from the template, creates
`chats.yaml` from the example, and installs the `tg` skill into `~/.claude/skills/`
with this repo's path baked in. It will print "SETUP NOT COMPLETE" with the remaining
steps: that is expected on the first run.

If it warns that `ffmpeg` is missing, that disables video frames and video audio transcription. You can
ignore it, or install it with `brew install ffmpeg` (needs Homebrew).

## Step 2: fill credentials

Write the user's values into `~/.tg-session/.env`. Edit these three lines:

```
MODE=userbot
TG_API_ID=<the api_id>
TG_API_HASH=<the api_hash>
TG_PHONE=<the phone, e.g. +15551234567>
```

`MODE=userbot` is required: the template defaults to `MODE=bot`, and leaving it there
blocks the whole userbot flow (login, `--list-dialogs`). Leave `TG_SESSION_PATH` as
install.py set it. Do not commit this file anywhere.

## Step 3: log in (human step)

The login needs the code Telegram sends to the user's phone or app. An agent cannot type
it, so ask the user to run this themselves. In Claude Code they can prefix it with `!`:

```
! cd <repo> && uv run python3 login.py
```

It will prompt for the phone code (and the 2FA password, if the account has one). On
success it prints `Logged in as ...` and saves the session file.

## Step 4: choose the chats

Find the chat ids the user wants to monitor. This needs the session, so the poller must
not be running yet (it is not, at this point):

```bash
uv run python3 poller.py --list-dialogs
```

This prints `id<TAB>name` for every dialog. Edit `chats.yaml`: for each chat set `alias`
(a short `[a-z0-9_-]` name), `id`, `name`, and `bootstrap`:

- `head` — only new messages from now on (default, safest)
- `<message_id>` — start just after that message (to pull in some recent history)
- `all` — full backfill (slow, downloads every attachment)

See the comments in `chats.example.yaml` for the full field reference.

## Step 5: second install pass

```bash
python3 install.py
```

Now that credentials, session, and chats exist, this generates the launchd service and
starts it. It should print "DONE. The poller is running under launchd."

## Verify

```bash
launchctl list | grep tg-hub        # shows the PID and last exit code
tail -f var/logs/<alias>.log        # new messages appear here
tail var/errors.log                 # any problems land here
```

Send a message in one of the monitored chats; within ~60s a line should appear in its log.

## Managing the service

```bash
# Restart (launchd revives it): 
pkill -f poller.py

# Actually stop it (e.g. to run --list-dialogs, which needs the session lock):
launchctl unload ~/Library/LaunchAgents/com.tg-hub.plist
launchctl load   ~/Library/LaunchAgents/com.tg-hub.plist
```

`pkill` alone does not stop monitoring: launchd restarts the process. Use `launchctl
unload` to stop it for real.

## Re-running install.py

It is idempotent: safe to run any number of times. It never overwrites a filled-in `.env`
or an existing `chats.yaml`, and it reloads the service.

## Optional: voice and video transcription

Without it, voice messages still appear in the log with their file path and a
`<voice:...>` marker, just without the transcript. To enable it (offline, free, Apple
Silicon), install the [transcribe skill](https://github.com/ArLeyar/transcribe-skill):

```bash
curl -fsSL https://raw.githubusercontent.com/ArLeyar/transcribe-skill/main/install.sh | bash
```

The poller finds it automatically (`~/.claude/skills/transcribe`), no restart needed.
Alternatively, point `TG_TRANSCRIBE_SCRIPT` in `~/.tg-session/.env` at any script that
takes `<audio_file> -o <out.txt>` (and optionally `-p "<domain prompt>"`); PEP 723
inline dependencies are honored.
