#!/usr/bin/env python3
"""One-shot installer for the tg-hub poller on macOS. Safe to re-run (idempotent).

Designed to be run by an agent, non-interactively:

    python3 install.py

Steps:
  1. Ensure `uv` exists (installs it via the official standalone script, no sudo).
  2. `uv sync` to install Python dependencies.
  3. Warn if ffmpeg is missing (optional: only video-frame extraction needs it).
  4. Ensure ~/.tg-session/ (700) and its .env (600); validate the required keys.
  5. Ensure chats.yaml exists (copied from chats.example.yaml).
  6. Install the bundled `tg` skill into ~/.claude/skills/tg (a copy with this
     repo's actual path substituted in).
  7. If credentials are filled in AND the session exists, generate the launchd
     plist and load the service. Otherwise print exactly what is left to do.

This script never logs in the userbot session: that needs an interactive phone
code a script cannot supply. Run `uv run python3 login.py` once for that.
"""

import json
import os
import shutil
import subprocess
import sys
import urllib.request
from pathlib import Path

REPO = Path(__file__).resolve().parent
SESSION_DIR = Path.home() / ".tg-session"
ENV = SESSION_DIR / ".env"
LABEL = "com.tg-hub"
PLIST_TMPL = REPO / "launchd" / "com.tg-hub.plist.tmpl"
PLIST_OUT = Path.home() / "Library" / "LaunchAgents" / f"{LABEL}.plist"
SKILL_SRC = REPO / "skills" / "tg"
SKILL_DST = Path.home() / ".claude" / "skills" / "tg"

USERBOT_KEYS = ("TG_API_ID", "TG_API_HASH", "TG_SESSION_PATH")  # bot mode needs none of these


def say(msg: str) -> None:
    print(f"[install] {msg}", flush=True)


def run(cmd: list[str], **kw) -> subprocess.CompletedProcess:
    say("$ " + " ".join(cmd))
    return subprocess.run(cmd, check=True, **kw)


def ensure_uv() -> str:
    uv = shutil.which("uv") or shutil.which("uv", path=f"{Path.home()}/.local/bin")
    if uv:
        return uv
    say("uv not found; installing via the official standalone script (no sudo)")
    # The installer drops uv into ~/.local/bin without touching system dirs.
    run(["sh", "-c", "curl -LsSf https://astral.sh/uv/install.sh | sh"])
    uv = shutil.which("uv") or shutil.which("uv", path=f"{Path.home()}/.local/bin")
    if not uv:
        sys.exit("[install] uv still not on PATH after install. Add ~/.local/bin to PATH and re-run.")
    return uv


def read_env() -> dict[str, str]:
    if not ENV.exists():
        return {}
    out = {}
    for line in ENV.read_text().splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, _, v = line.partition("=")
        out[k.strip()] = v.strip()
    return out


def ensure_env() -> dict[str, str]:
    SESSION_DIR.mkdir(mode=0o700, exist_ok=True)
    os.chmod(SESSION_DIR, 0o700)
    if not ENV.exists():
        tmpl = (REPO / ".env.example").read_text()
        # Default the session path into the shared session dir.
        tmpl = tmpl.replace("SESSION_DIR", str(SESSION_DIR))
        ENV.write_text(tmpl)
        say(f"created {ENV} from template")
    os.chmod(ENV, 0o600)  # re-assert on every run: a restore/copy may have loosened it
    env = read_env()
    return env


def env_mode(env: dict[str, str]) -> str:
    return (env.get("MODE") or "userbot").strip().lower()


def env_ready(env: dict[str, str]) -> bool:
    if env_mode(env) == "bot":
        return bool(env.get("TG_BOT_TOKEN"))  # Bot API: the token is the whole setup
    return (all(env.get(k) for k in USERBOT_KEYS)
            and bool(env.get("TG_PHONE")) and not env["TG_PHONE"].startswith("+10000000000"))


def check_bot_token(token: str) -> bool:
    """getMe before loading the service: a mistyped/revoked token would otherwise
    print DONE and leave launchd in a silent 30s crash loop."""
    try:
        with urllib.request.urlopen(
                f"https://api.telegram.org/bot{token}/getMe", timeout=15) as r:
            me = json.load(r).get("result", {})
    except Exception as e:
        say(f"ERROR: token check failed ({type(e).__name__}). Wrong/revoked token, or no network.")
        return False
    say(f"token OK: bot @{me.get('username')}")
    if not me.get("can_read_all_group_messages"):
        say("WARNING: privacy mode is ON for this bot. It will NOT see normal group "
            "messages. Fix: @BotFather -> /setprivacy -> Disable, then re-add the bot "
            "to the group.")
    return True


def ensure_chats() -> bool:
    """True only when chats.yaml holds REAL content. Existence is not enough: after
    the first pass the file exists as an untouched template copy, and treating that
    as configured would print an unqualified DONE while fake ids match nothing and
    errors.log stays deceptively quiet."""
    dst = REPO / "chats.yaml"
    example = (REPO / "chats.example.yaml").read_text()
    if not dst.exists():
        dst.write_text(example)
        say("created chats.yaml from example; edit the chat ids before real use")
        return False
    return dst.read_text() != example


def link_skill() -> None:
    """Install the skill as a COPY with the real repo path substituted.

    The skill text references the hub by path; the recipient may have cloned
    anywhere (Downloads, Desktop). A symlink would keep the placeholder path and
    every command in the skill would point at a directory that does not exist.
    """
    if SKILL_DST.is_symlink() or (SKILL_DST.exists() and not (SKILL_DST / ".installed-by-tg-assistant").exists()):
        say(f"note: {SKILL_DST} exists and is not ours; leaving it alone")
        return
    SKILL_DST.mkdir(parents=True, exist_ok=True)
    body = (SKILL_SRC / "SKILL.md").read_text().replace("~/projects/tg-assistant", str(REPO))
    (SKILL_DST / "SKILL.md").write_text(body)
    (SKILL_DST / ".installed-by-tg-assistant").touch()
    say(f"installed skill {SKILL_DST} (hub path: {REPO})")


def gen_and_load_plist(uv: str) -> None:
    def esc(s: str) -> str:  # plist is XML; an `&` in a folder name would corrupt it
        return s.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")

    uv_dir = str(Path(uv).parent)
    path_env = f"{uv_dir}:/opt/homebrew/bin:/usr/bin:/bin:/usr/sbin:/sbin"
    body = PLIST_TMPL.read_text()
    body = (body.replace("__LABEL__", LABEL)
                .replace("__UV_PATH__", esc(uv))
                .replace("__WORKDIR__", esc(str(REPO)))
                .replace("__PATH__", esc(path_env)))
    PLIST_OUT.parent.mkdir(parents=True, exist_ok=True)
    PLIST_OUT.write_text(body)
    (REPO / "var").mkdir(exist_ok=True)
    subprocess.run(["launchctl", "unload", str(PLIST_OUT)], capture_output=True)
    run(["launchctl", "load", str(PLIST_OUT)])
    say(f"service loaded ({LABEL}); check: launchctl list | grep tg-hub")


def update() -> None:
    """Pull the latest hub code, then fall through to the normal (idempotent) install:
    uv sync picks up new deps, the skill copy is refreshed, the service is reloaded
    with the new code. ff-only: locally edited code fails loudly instead of merging.

    Note: --update runs whatever is on origin/main, unverified. That is the same trust
    you extended by cloning the repo; keep the remote you trust.
    """
    run(["git", "-C", str(REPO), "fetch", "--quiet", "origin", "main"])
    before = subprocess.run(["git", "-C", str(REPO), "rev-parse", "HEAD"],
                            capture_output=True, text=True).stdout.strip()
    run(["git", "-C", str(REPO), "pull", "--ff-only", "origin", "main"])
    after = subprocess.run(["git", "-C", str(REPO), "rev-parse", "HEAD"],
                           capture_output=True, text=True).stdout.strip()
    if before == after:
        say("already up to date; nothing to do")
        raise SystemExit(0)  # don't churn a healthy service when nothing changed
    say(f"updated {before[:7]} -> {after[:7]}")


def main() -> None:
    if "--update" in sys.argv:
        update()
    say(f"repo: {REPO}")
    uv = ensure_uv()
    run([uv, "sync"], cwd=REPO)

    if not shutil.which("ffmpeg"):
        say("WARNING: ffmpeg not found. Video frame extraction AND video audio "
            "transcription are disabled until you run `brew install ffmpeg`. Voice "
            "messages and everything else still work.")

    env = ensure_env()
    chats_ok = ensure_chats()
    link_skill()

    m = env_mode(env)
    creds_ok = env_ready(env)
    if creds_ok and m == "bot":
        creds_ok = check_bot_token(env["TG_BOT_TOKEN"])
    # A bot authorizes with its token on the first poller start, so no pre-existing
    # session is required. A userbot needs the login.py session before it can run.
    if m == "bot":
        session_ok = True
    else:
        session = Path(env["TG_SESSION_PATH"] + ".session") if env.get("TG_SESSION_PATH") else None
        session_ok = bool(session and session.exists())

    # Bot mode starts even with the template chats.yaml: the id-discovery flow NEEDS a
    # running service (send a message in the chat -> its id lands in var/errors.log).
    if creds_ok and session_ok and (chats_ok or m == "bot"):
        gen_and_load_plist(uv)
        say(f"DONE. The poller is running under launchd (mode={m}).")
        if not chats_ok:
            say("Next: send a message in the target chat, read its id from var/errors.log, "
                "put it into chats.yaml, then restart: pkill -f poller.py")
        return

    say("SETUP NOT COMPLETE. Remaining steps:")
    if not creds_ok:
        if m == "bot":
            say(f"  - fill {ENV}: TG_BOT_TOKEN (from @BotFather; that's the only secret needed)")
        else:
            say(f"  - fill {ENV}: TG_API_ID, TG_API_HASH, TG_PHONE (from https://my.telegram.org)")
    if not session_ok:
        say("  - log in once (needs the SMS code, a human must run this):")
        say(f"      cd {REPO} && uv run python3 login.py")
    # Chats hint only once credentials are in: before that, mentioning a service that
    # cannot start yet just gives an agent a premature instruction to act on.
    if not chats_ok and creds_ok:
        hint = ("start the service, send a message in the chat, then read the id from var/errors.log"
                if m == "bot" else "find them: uv run python3 poller.py --list-dialogs")
        say(f"  - edit {REPO / 'chats.yaml'} with real chat ids ({hint})")
    say("Then re-run: python3 install.py")


if __name__ == "__main__":
    main()
