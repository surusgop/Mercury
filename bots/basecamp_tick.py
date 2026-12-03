"""One Basecamp check for a Mercury Basecamp bot: read what's new, draft replies, post the
approval cards, and post the replies an approver released ("send 12") in Basecamp.

Hermes' scheduler runs this as the bot's no-agent cron job. Mercury writes it into the
bot's profile (scripts/basecamp_tick.py) on every start with the two paths below filled
in, so change bots/basecamp_tick.py in the Mercury repo rather than the copy.

The bot's files live in BOT_DIR: config.toml and credentials.json (uploaded on the Bots
page), bcbot's state.db, and activity.jsonl, where each check that found or did something
is recorded for the Bots page. The OpenRouter key for drafting is the profile's own
(Mercury copies the Setup key into every bot).
"""

from __future__ import annotations

import contextlib
import io
import json
import os
import sys
import time
from pathlib import Path

BOT_DIR = Path("__BOT_DIR__")
BCBOT_DIR = "__BCBOT_DIR__"
PROFILE = Path(__file__).resolve().parents[1]
ACTIVITY_KEEP = 500
KEYS = ("OPENROUTER_API_KEY", "OPENAI_API_KEY", "ANTHROPIC_API_KEY")


def now_iso() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


def load_profile_keys() -> None:
    """The model keys from the profile's .env (scheduled scripts get no secrets of their own)."""
    try:
        lines = (PROFILE / ".env").read_text(encoding="utf-8").splitlines()
    except OSError:
        return
    for line in lines:
        line = line.strip()
        if line.startswith("export "):
            line = line[7:].strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        value = value.strip().strip('"').strip("'")
        if key.strip() in KEYS and value:
            os.environ.setdefault(key.strip(), value)


def record(entry: dict) -> None:
    """Append to activity.jsonl, keeping the newest ACTIVITY_KEEP entries."""
    path = BOT_DIR / "activity.jsonl"
    try:
        with path.open("a", encoding="utf-8") as f:
            f.write(json.dumps(entry) + "\n")
        lines = path.read_text(encoding="utf-8").splitlines()
        if len(lines) > ACTIVITY_KEEP * 2:
            tmp = path.with_suffix(".tmp")
            tmp.write_text("\n".join(lines[-ACTIVITY_KEEP:]) + "\n", encoding="utf-8")
            tmp.replace(path)
    except OSError as exc:
        print(f"could not record activity: {exc}", file=sys.stderr)


def did_something(summary: dict) -> bool:
    new = summary.get("new") or {}
    return bool(sum(int(v or 0) for v in new.values()) or summary.get("drafted")
                or summary.get("requested") or summary.get("decisions"))


def main() -> int:
    for name in ("config.toml", "credentials.json"):
        if not (BOT_DIR / name).is_file():
            print(f"Not set up yet: add this bot's {name} on Mercury's Bots page.", file=sys.stderr)
            return 2
    load_profile_keys()
    if BCBOT_DIR not in sys.path:
        sys.path.insert(0, BCBOT_DIR)
    out, err = io.StringIO(), io.StringIO()
    error = None
    try:
        from bcbot import cli
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            cli.main(["--config", str(BOT_DIR / "config.toml"), "run"])
    except SystemExit as exc:  # bcbot's own config / usage errors
        if exc.code not in (None, 0):
            error = str(exc.code) if not isinstance(exc.code, int) else f"bcbot exited with {exc.code}"
    except Exception as exc:  # Basecamp or sign-in failures: report them, never a bare traceback
        error = f"{type(exc).__name__}: {exc}"
    notes = [line for line in err.getvalue().splitlines() if line.strip()][-20:]
    if notes:
        print("\n".join(notes), file=sys.stderr)
    text = out.getvalue().strip()
    summary: dict = {}
    if text:
        print(text)
        try:
            summary = json.loads(text.splitlines()[-1])
        except ValueError:
            summary = {}
    if error:
        record({"at": now_iso(), "error": error[:1000], "notes": notes})
        print(error, file=sys.stderr)
        return 1
    if did_something(summary) or notes:
        record({"at": now_iso(), **summary, "notes": notes})
    return 0


if __name__ == "__main__":
    sys.exit(main())
