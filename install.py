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
  6. Symlink the bundled `tg` skill into ~/.claude/skills/tg.
  7. If credentials are filled in AND the session exists, generate the launchd
     plist and load the service. Otherwise print exactly what is left to do.

This script never logs in the userbot session: that needs an interactive phone
code a script cannot supply. Run `uv run python3 login.py` once for that.
"""

import os
import shutil
import subprocess
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parent
SESSION_DIR = Path.home() / ".tg-session"
ENV = SESSION_DIR / ".env"
LABEL = "com.tg-hub"
PLIST_TMPL = REPO / "launchd" / "com.tg-hub.plist.tmpl"
PLIST_OUT = Path.home() / "Library" / "LaunchAgents" / f"{LABEL}.plist"
SKILL_SRC = REPO / "skills" / "tg"
SKILL_DST = Path.home() / ".claude" / "skills" / "tg"

BASE_KEYS = ("TG_API_ID", "TG_API_HASH", "TG_SESSION_PATH")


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
        os.chmod(ENV, 0o600)
        say(f"created {ENV} from template; fill TG_API_ID / TG_API_HASH / TG_PHONE")
    env = read_env()
    return env


def env_mode(env: dict[str, str]) -> str:
    return (env.get("MODE") or "userbot").strip().lower()


def env_ready(env: dict[str, str]) -> bool:
    if not all(env.get(k) for k in BASE_KEYS):
        return False
    if env_mode(env) == "bot":
        return bool(env.get("TG_BOT_TOKEN"))
    return bool(env.get("TG_PHONE")) and not env["TG_PHONE"].startswith("+10000000000")


def ensure_chats() -> bool:
    dst = REPO / "chats.yaml"
    if dst.exists():
        return True
    shutil.copy(REPO / "chats.example.yaml", dst)
    say("created chats.yaml from example; edit the chat ids before real use")
    return False


def link_skill() -> None:
    SKILL_DST.parent.mkdir(parents=True, exist_ok=True)
    if SKILL_DST.is_symlink() or SKILL_DST.exists():
        if SKILL_DST.resolve() == SKILL_SRC.resolve():
            return
        say(f"note: {SKILL_DST} exists and points elsewhere; leaving it alone")
        return
    SKILL_DST.symlink_to(SKILL_SRC, target_is_directory=True)
    say(f"linked skill {SKILL_DST} -> {SKILL_SRC}")


def gen_and_load_plist(uv: str) -> None:
    uv_dir = str(Path(uv).parent)
    path_env = f"{uv_dir}:/opt/homebrew/bin:/usr/bin:/bin:/usr/sbin:/sbin"
    body = PLIST_TMPL.read_text()
    body = (body.replace("__LABEL__", LABEL)
                .replace("__UV_PATH__", uv)
                .replace("__WORKDIR__", str(REPO))
                .replace("__PATH__", path_env))
    PLIST_OUT.parent.mkdir(parents=True, exist_ok=True)
    PLIST_OUT.write_text(body)
    (REPO / "var").mkdir(exist_ok=True)
    subprocess.run(["launchctl", "unload", str(PLIST_OUT)], capture_output=True)
    run(["launchctl", "load", str(PLIST_OUT)])
    say(f"service loaded ({LABEL}); check: launchctl list | grep tg-hub")


def main() -> None:
    say(f"repo: {REPO}")
    uv = ensure_uv()
    run([uv, "sync"], cwd=REPO)

    if not shutil.which("ffmpeg"):
        say("WARNING: ffmpeg not found. Video frame extraction is disabled until you run "
            "`brew install ffmpeg`. Voice and everything else still work.")

    env = ensure_env()
    chats_ok = ensure_chats()
    link_skill()

    m = env_mode(env)
    creds_ok = env_ready(env)
    # A bot authorizes with its token on the first poller start, so no pre-existing
    # session is required. A userbot needs the login.py session before it can run.
    if m == "bot":
        session_ok = True
    else:
        session = Path(env["TG_SESSION_PATH"] + ".session") if env.get("TG_SESSION_PATH") else None
        session_ok = bool(session and session.exists())

    if creds_ok and session_ok and chats_ok:
        gen_and_load_plist(uv)
        say(f"DONE. The poller is running under launchd (mode={m}).")
        return

    say("SETUP NOT COMPLETE. Remaining steps:")
    if not creds_ok:
        keys = "TG_API_ID, TG_API_HASH, TG_BOT_TOKEN" if m == "bot" else "TG_API_ID, TG_API_HASH, TG_PHONE"
        say(f"  - fill {ENV}: {keys}")
        if m == "bot":
            say("    (API id/hash from https://my.telegram.org; bot token from @BotFather)")
    if not session_ok:
        say("  - log in once (needs the SMS code, a human must run this):")
        say(f"      cd {REPO} && uv run python3 login.py")
    if not chats_ok:
        hint = ("get the id from @userinfobot or the log after the bot joins"
                if m == "bot" else "find them: uv run python3 poller.py --list-dialogs")
        say(f"  - edit {REPO / 'chats.yaml'} with real chat ids ({hint})")
    say("Then re-run: python3 install.py")


if __name__ == "__main__":
    main()
