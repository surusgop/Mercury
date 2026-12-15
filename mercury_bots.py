"""Mercury's bots: Hermes profiles that work on their own, on a schedule, on Railway.

A bot is a Hermes profile (HERMES_HOME/profiles/<name>) plus Mercury's record of it
(MERCURY_DIR/bots/<name>/bot.json). Its work is ordinary Hermes cron jobs in that
profile, named "[bot:<name>] <task>" like the bots of Hermes' desktop app, so the one
gateway Mercury runs schedules and runs them, and they also show on the Hermes
dashboard's Cron page. Mercury changes jobs through the dashboard's cron API, which
validates them and locks the store, and reads their state (cron/jobs.json) and results
(cron/output/<job>/<time>.md) straight from the volume.

Two kinds of bot:
  basecamp  a Basecamp bot ported from basecamp-bot (bots/bcbot). One no-agent job runs
            bots/basecamp_tick.py: read what's new, draft replies with the model, post
            approval cards, post what an approver released. Its config.toml and
            credentials.json are uploaded on the Bots page into the bot's folder.
  task      an AI task bot: agent jobs (a prompt on a schedule) with the staff chat's
            Databricks tools. Each run's final answer is the result on the Bots page.

Only admins see /bots or call its API.
"""

from __future__ import annotations

import asyncio
import json
import os
import re
import shutil
import sqlite3
import sys
import tempfile
import time
import tomllib
from contextlib import closing
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Awaitable, Callable, Optional

from starlette.requests import Request
from starlette.responses import JSONResponse, Response
from starlette.routing import Route

NAME_RE = re.compile(r"^[a-z][a-z0-9-]{1,39}$")
RESERVED_NAMES = frozenset({"default", "staff", "optimizer", "bots", "admin", "mercury"})
KINDS = ("basecamp", "task")
BASECAMP_JOB = "Basecamp check"
BASECAMP_SCRIPT = "basecamp_tick.py"
BASECAMP_SCHEDULE = "every 1m"
SETUP_PAUSE = "Waiting for its Basecamp settings on the Bots page"
CREDENTIAL_KEYS = ("access_token", "refresh_token", "client_id", "client_secret", "redirect_uri")
FAILED = frozenset({"error", "blocked_config", "delivery_failed"})
TITLE_MAX, DESCRIPTION_MAX, PROMPT_MAX, INSTRUCTIONS_MAX = 80, 300, 8_000, 12_000
CONFIG_MAX, CREDENTIALS_MAX, SCHEDULE_MAX = 64_000, 16_000, 120
RUN_TEXT_MAX = 20_000
_RUN_FILE = re.compile(r"^(\d{4}-\d{2}-\d{2})_(\d{2})-(\d{2})-(\d{2})\.md$")
_MERCURY_PIN = re.compile(r"(?m)^# Set by Mercury:.*\n?")


class BotError(Exception):
    """A request Mercury can't carry out, with the message to show and an HTTP status."""

    def __init__(self, message: str, status: int = 400):
        super().__init__(message)
        self.status = status


def now_iso(clock: Callable[[], float] = time.time) -> str:
    return datetime.fromtimestamp(clock(), timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def slugify(title: str) -> str:
    slug = re.sub(r"[^a-z0-9]+", "-", (title or "").lower()).strip("-")
    if slug and not slug[0].isalpha():
        slug = "bot-" + slug
    return slug[:40].strip("-")


def job_name(bot: str, title: str) -> str:
    return f"[bot:{bot}] {title}"


def job_title(bot: str, name: str) -> str:
    prefix = f"[bot:{bot}] "
    return name[len(prefix):] if name.startswith(prefix) else name


def _text(value: Any, label: str, limit: int, *, required: bool = True) -> str:
    if value is None:
        value = ""
    if not isinstance(value, str):
        raise BotError(f"{label} must be text.")
    value = value.strip()
    if required and not value:
        raise BotError(f"{label} is required.")
    if len(value) > limit:
        raise BotError(f"{label} is limited to {limit:,} characters.")
    return value


def _atomic_write(path: Path, data: str, *, private: bool = False) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as f:
            f.write(data)
        if private:
            os.chmod(tmp, 0o600)
        os.replace(tmp, path)
    except BaseException:
        Path(tmp).unlink(missing_ok=True)
        raise


# ── reading Hermes' cron store and results ──────────────────────────────────────
def read_jobs(home: Path) -> list[dict]:
    """The profile's cron jobs (cron/jobs.json, written atomically by Hermes)."""
    try:
        data = json.loads((home / "cron" / "jobs.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return []
    jobs = data.get("jobs") if isinstance(data, dict) else data
    return [j for j in jobs or [] if isinstance(j, dict) and j.get("id")]


def run_text(doc: str) -> str:
    """What a run's output document says: the agent's answer, or a script's output."""
    if "## Response" in doc:
        return doc.rpartition("## Response")[2].strip()
    _head, sep, rest = doc.partition("\n---\n")
    return (rest if sep else doc).strip()


def read_runs(home: Path, job_id: str, limit: int = 5) -> list[dict]:
    """The job's newest output documents. Their names are run times in the bot's time zone."""
    folder = home / "cron" / "output" / job_id
    try:
        names = sorted((n for n in os.listdir(folder) if _RUN_FILE.match(n)), reverse=True)[:limit]
    except OSError:
        return []
    runs = []
    for name in names:
        m = _RUN_FILE.match(name)
        try:
            doc = (folder / name).read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        text = run_text(doc)
        runs.append({"at": f"{m.group(1)} {m.group(2)}:{m.group(3)}", "text": text[:RUN_TEXT_MAX],
                     "truncated": len(text) > RUN_TEXT_MAX})
    return runs


def job_view(bot: str, job: dict) -> dict:
    schedule = job.get("schedule") if isinstance(job.get("schedule"), dict) else {}
    return {
        "id": job["id"],
        "title": job_title(bot, str(job.get("name") or "")),
        "schedule": job.get("schedule_display") or schedule.get("display") or schedule.get("expr") or "",
        "schedule_kind": schedule.get("kind"),
        "minutes": schedule.get("minutes"),
        "expr": schedule.get("expr"),
        "enabled": bool(job.get("enabled", True)) and job.get("state") != "paused",
        "state": job.get("state"),
        "paused_reason": job.get("paused_reason"),
        "last_run_at": job.get("last_run_at"),
        "last_status": job.get("last_status"),
        "last_error": (str(job.get("last_error") or "")[:2000]) or None,
        "next_run_at": job.get("next_run_at"),
        "no_agent": bool(job.get("no_agent")),
        "prompt": job.get("prompt") or "",
        "runs": (job.get("repeat") or {}).get("completed") if isinstance(job.get("repeat"), dict) else None,
    }


def bot_owner(bot: dict) -> str:
    """The admin who created the bot (and may make it private)."""
    return str(bot.get("created_by") or "").strip().lower()


def visible_to(bot: dict, email: Optional[str]) -> bool:
    """A private bot (e.g. one signed in as its owner's own Basecamp account) is its owner's
    alone: other admins don't see it on /bots, can't use it through the assistant, and get
    none of its drafts on Signal."""
    return not bot.get("private") or (bool(email) and bot_owner(bot) == str(email).strip().lower())


def bot_status(kind: str, jobs: list[dict], ready: bool) -> str:
    if kind == "basecamp" and (not ready or not jobs):
        return "setup"
    if not jobs:
        return "idle"
    active = [j for j in jobs if j["enabled"]]
    if not active:
        return "paused"
    if any(j["last_status"] in FAILED for j in active):
        return "failing"
    return "running"


# ── Basecamp bots (bcbot) ─────────────────────────────────────────────────────
def load_bcbot(bcbot_parent: Path):
    """Mercury's copy of bcbot (bots/bcbot): its config and API modules."""
    path = str(bcbot_parent)
    if path not in sys.path:
        sys.path.insert(0, path)
    import bcbot.api
    import bcbot.config
    return bcbot.config, bcbot.api


def normalize_basecamp_config(text: Any, bot_dir: Path) -> str:
    """Point an uploaded config.toml at the bot's own files on the volume (credentials.json,
    state.db) and make it use only them, whatever paths it had where it came from."""
    text = _text(text, "config.toml", CONFIG_MAX).replace("\r\n", "\n")
    text = _MERCURY_PIN.sub("", text)
    for key in ("credentials", "state_db", "token_env"):
        text = re.sub(rf"(?m)^{key}[ \t]*=.*\n?", "", text)
    pinned = ("# Set by Mercury: this bot's own files on the Railway volume.\n"
              f"credentials = {json.dumps(str(bot_dir / 'credentials.json'))}\n"
              f"state_db = {json.dumps(str(bot_dir / 'state.db'))}\n"
              'token_env = ""\n\n')
    text = pinned + text.lstrip("\n")
    try:
        tomllib.loads(text)
    except tomllib.TOMLDecodeError as exc:
        raise BotError(f"config.toml isn't valid TOML: {exc}") from None
    return text


def basecamp_settings(text: str, bcbot_parent: Path) -> dict:
    """bcbot's own reading of a config, so whatever bcbot would refuse is refused here; summarized."""
    config, _api = load_bcbot(bcbot_parent)
    with tempfile.TemporaryDirectory() as tmp:
        path = Path(tmp) / "config.toml"
        path.write_text(text, encoding="utf-8")
        try:
            cfg = config.load(path)
        except SystemExit as exc:
            raise BotError(str(exc.code).removeprefix("bcbot: ")) from None
        except (TypeError, ValueError) as exc:
            raise BotError(f"config.toml: {exc}") from None
    src = cfg.sources
    watching = [name for name, on in (("mentions", src.mentions), ("pings", src.pings),
                                      ("assignments", getattr(src, "assignments", False)),
                                      ("inbox", getattr(src, "inbox", False))) if on]
    watching += [f"Campfire of project {p}" for p in src.campfires]
    watching += [f"all activity in project {p}" for p in src.activity]
    warnings = []
    if not cfg.approval.bucket_chat:
        warnings.append("No approval chat ([approval].chat): drafts are never shown to anyone, so nothing is ever posted.")
    elif not cfg.approval.approvers:
        warnings.append("No approvers ([approval].approvers): nobody can release a draft.")
    if not cfg.llm.provider:
        warnings.append("No [llm].provider: the bot queues new items but never drafts replies.")
    elif cfg.llm.provider not in ("openrouter", "hermes"):
        warnings.append(f"Drafting uses {cfg.llm.provider}; its key must be in the bot's Hermes profile .env "
                        "(Mercury only copies the OpenRouter key).")
    return {"account_id": cfg.account_id, "persona": cfg.persona or "", "voice": cfg.voice or "",
            "watching": watching, "approval_chat": bool(cfg.approval.bucket_chat),
            "approvers": len(cfg.approval.approvers),
            "model": f"{cfg.llm.provider} · {cfg.llm.model}" if cfg.llm.provider else "", "warnings": warnings}


def parse_credentials(raw: Any) -> dict:
    """A bcbot credentials.json (from `bcbot auth login`), checked for every field bcbot needs."""
    if isinstance(raw, (bytes, bytearray)):
        raw = raw.decode("utf-8", errors="replace")
    if not isinstance(raw, str) or not raw.strip():
        raise BotError("Upload the bot's credentials.json.")
    if len(raw) > CREDENTIALS_MAX:
        raise BotError("That file is too large to be a credentials.json.")
    try:
        data = json.loads(raw)
    except ValueError:
        raise BotError("That isn't a credentials.json file (it isn't JSON).") from None
    if not isinstance(data, dict):
        raise BotError("That isn't a credentials.json file.")
    missing = [k for k in CREDENTIAL_KEYS if not isinstance(data.get(k), str) or not data[k].strip()]
    if missing:
        raise BotError(f"That file is missing {', '.join(missing)}. Upload the credentials.json bcbot "
                       "wrote when the bot's Basecamp user signed in.")
    return {k: data[k] for k in (*CREDENTIAL_KEYS, "expires_at") if k in data}


def credentials_view(bot_dir: Path) -> dict:
    """Whether the bot has a Basecamp sign-in, without any secret."""
    try:
        data = json.loads((bot_dir / "credentials.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {"present": False}
    expires = data.get("expires_at") if isinstance(data, dict) else None
    return {"present": True, "access_expires_at": expires if isinstance(expires, (int, float)) else None,
            "refreshable": bool(isinstance(data, dict) and data.get("refresh_token"))}


def basecamp_whoami(bot_dir: Path, bcbot_parent: Path) -> dict:
    """Sign in to Basecamp as the bot (refreshing its token if due) and say who that is."""
    config, api = load_bcbot(bcbot_parent)
    cfg = config.load(bot_dir / "config.toml")
    me = api.Client(cfg).me()
    return {"name": me.get("name") or "", "email": me.get("email_address") or "", "account_id": cfg.account_id}


def basecamp_queue(bot_dir: Path, limit: int = 8) -> dict:
    """bcbot's queue (state.db, read-only): items waiting for a draft, drafts, the latest ones."""
    empty = {"waiting": 0, "pending": 0, "drafts": []}
    path = bot_dir / "state.db"
    if not path.is_file():
        return empty
    try:
        with closing(sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=2)) as db:
            db.row_factory = sqlite3.Row
            waiting = db.execute("SELECT count(*) FROM items WHERE status='new'").fetchone()[0]
            pending = db.execute("SELECT count(*) FROM drafts WHERE status='pending'").fetchone()[0]
            rows = db.execute(
                "SELECT d.id, d.status, d.body, d.created_at, d.decided_at, d.posted_url, d.note, "
                "i.project, i.author, i.source, i.excerpt, i.app_url "
                "FROM drafts d JOIN items i ON i.key = d.item_key ORDER BY d.id DESC LIMIT ?", (limit,)).fetchall()
    except sqlite3.Error:
        return empty
    drafts = [{**dict(r), "body": (r["body"] or "")[:2000], "excerpt": (r["excerpt"] or "")[:500]} for r in rows]
    return {"waiting": waiting, "pending": pending, "drafts": drafts}


def read_activity(bot_dir: Path, limit: int = 30) -> list[dict]:
    """The Basecamp checks that found or did something (activity.jsonl), newest first."""
    try:
        lines = (bot_dir / "activity.jsonl").read_text(encoding="utf-8").splitlines()
    except OSError:
        return []
    out = []
    for line in reversed(lines):
        try:
            entry = json.loads(line)
        except ValueError:
            continue
        if isinstance(entry, dict):
            out.append(entry)
        if len(out) >= limit:
            break
    return out


# ── the manager ───────────────────────────────────────────────────────────────
@dataclass
class BotsDeps:
    root: Path                     # MERCURY_DIR/bots: one folder per bot
    hermes_home: Path              # HERMES_HOME; a bot's profile is profiles/<name>
    bots_src: Path                 # the repo's bots/ folder: bcbot/ and basecamp_tick.py
    templates: Path                # templates/agents/bots
    data_reference: Path           # what task bots know about Surus data (the staff prompt)
    # (method, path, params, body) -> (HTTP status, JSON) on the Hermes dashboard's API
    dashboard: Callable[[str, str, Optional[dict], Optional[dict]], Awaitable[tuple[int, Any]]]
    # (bot record, SOUL text) -> the Hermes profile exists and has the bot's settings
    provision: Callable[[dict, str], Awaitable[None]]
    remove_profile: Callable[[str], Awaitable[None]]
    timezone: str = "America/Chicago"
    clock: Callable[[], float] = time.time


class BotManager:
    def __init__(self, deps: BotsDeps):
        self.d = deps
        self._lock = asyncio.Lock()

    # ── records ───────────────────────────────────────────────────────────────
    def bot_dir(self, name: str) -> Path:
        return self.d.root / name

    def home(self, name: str) -> Path:
        return self.d.hermes_home / "profiles" / name

    def bots(self) -> list[dict]:
        try:
            folders = sorted(p for p in self.d.root.iterdir() if p.is_dir() and NAME_RE.match(p.name))
        except OSError:
            return []
        found = []
        for folder in folders:
            try:
                bot = json.loads((folder / "bot.json").read_text(encoding="utf-8"))
            except (OSError, ValueError):
                continue
            if isinstance(bot, dict) and bot.get("name") == folder.name and bot.get("kind") in KINDS:
                found.append(bot)
        return found

    def bots_for(self, email: Optional[str]) -> list[dict]:
        return [b for b in self.bots() if visible_to(b, email)]

    def get_for(self, name: str, email: Optional[str]) -> dict:
        bot = self.get(name)
        if not visible_to(bot, email):
            raise BotError("Bot not found.", 404)
        return bot

    def get(self, name: str) -> dict:
        if not isinstance(name, str) or not NAME_RE.match(name):
            raise BotError("Bot not found.", 404)
        try:
            bot = json.loads((self.bot_dir(name) / "bot.json").read_text(encoding="utf-8"))
        except (OSError, ValueError):
            raise BotError("Bot not found.", 404) from None
        if not isinstance(bot, dict) or bot.get("kind") not in KINDS:
            raise BotError("Bot not found.", 404)
        return bot

    def _save(self, bot: dict) -> None:
        _atomic_write(self.bot_dir(bot["name"]) / "bot.json", json.dumps(bot, indent=2) + "\n")

    # ── the Hermes profile and its files ──────────────────────────────────────
    def soul(self, bot: dict) -> str:
        if bot["kind"] == "basecamp":
            persona = bot.get("persona") or bot["title"]
            return (self.d.templates / "basecamp.md").read_text(encoding="utf-8").replace("__PERSONA__", persona)
        parts = [f"You are {bot['title']}, a Mercury bot for Surus Enterprises.",
                 "## Your job\n\n" + (bot.get("instructions") or bot.get("description") or bot["title"]).strip(),
                 (self.d.templates / "task.md").read_text(encoding="utf-8").strip()]
        try:
            parts.append("## Reference: Surus data\n\n" + self.d.data_reference.read_text(encoding="utf-8").strip())
        except OSError:
            pass
        return "\n\n".join(parts) + "\n"

    def write_tick_script(self, bot: dict) -> Path:
        """The bot's Basecamp check, with its folder and Mercury's bcbot filled in."""
        source = (self.d.bots_src / BASECAMP_SCRIPT).read_text(encoding="utf-8")
        script = (source.replace('"__BOT_DIR__"', json.dumps(str(self.bot_dir(bot["name"]))))
                  .replace('"__BCBOT_DIR__"', json.dumps(str(self.d.bots_src))))
        path = self.home(bot["name"]) / "scripts" / BASECAMP_SCRIPT
        try:
            current = path.read_text(encoding="utf-8")
        except OSError:
            current = None
        if current != script:
            _atomic_write(path, script)
        return path

    async def ensure(self, bot: dict) -> None:
        """Create or re-assert the bot's Hermes profile (settings, SOUL.md, keys, script)."""
        self.bot_dir(bot["name"]).mkdir(parents=True, exist_ok=True)
        await self.d.provision(bot, self.soul(bot))
        if bot["kind"] == "basecamp":
            self.write_tick_script(bot)

    async def ensure_all(self) -> list[str]:
        """At startup: every bot's profile, so a redeploy carries new settings and scripts."""
        ready = []
        for bot in self.bots():
            try:
                await self.ensure(bot)
                ready.append(bot["name"])
            except Exception as exc:  # one bot failing must never stop the others or Mercury
                print(f"[bots] could not set up {bot['name']}: {exc}", flush=True)
        return ready

    async def ensure_jobs(self) -> None:
        """Once the dashboard answers: every Basecamp bot has its check job (paused until set up)."""
        for bot in self.bots():
            if bot["kind"] == "basecamp" and self._check_job(bot["name"]) is None:
                try:
                    await self._create_check_job(bot)
                except BotError as exc:
                    print(f"[bots] could not schedule {bot['name']}'s Basecamp check: {exc}", flush=True)

    # ── the dashboard's cron API ──────────────────────────────────────────────
    async def _cron(self, method: str, path: str, bot: str, body: Optional[dict] = None) -> dict:
        try:
            status, payload = await self.d.dashboard(method, path, {"profile": bot}, body)
        except Exception as exc:
            raise BotError(f"The Hermes dashboard didn't answer ({type(exc).__name__}). "
                           "It restarts after a Setup save; try again in a minute.", 503) from None
        if status >= 400:
            detail = payload.get("detail") or payload.get("error") if isinstance(payload, dict) else None
            if isinstance(detail, list):  # FastAPI validation errors
                detail = "; ".join(str(d.get("msg", d)) if isinstance(d, dict) else str(d) for d in detail)
            raise BotError(f"Hermes refused that: {detail or f'HTTP {status}'}", 400 if status < 500 else 502)
        return payload if isinstance(payload, dict) else {}

    def jobs(self, name: str) -> list[dict]:
        return [job_view(name, j) for j in read_jobs(self.home(name))]

    def job(self, name: str, job_id: str) -> dict:
        for job in self.jobs(name):
            if job["id"] == job_id:
                return job
        raise BotError("Task not found.", 404)

    def _check_job(self, name: str) -> Optional[dict]:
        wanted = job_name(name, BASECAMP_JOB)
        return next((job_view(name, j) for j in read_jobs(self.home(name)) if j.get("name") == wanted), None)

    async def _create_check_job(self, bot: dict) -> dict:
        ready = self.basecamp_ready(bot["name"])
        body = {"name": job_name(bot["name"], BASECAMP_JOB), "schedule": BASECAMP_SCHEDULE,
                "no_agent": True, "script": BASECAMP_SCRIPT, "deliver": "local"}
        if not ready:
            body.update(paused=True, paused_reason=SETUP_PAUSE)
        return await self._cron("POST", "/api/cron/jobs", bot["name"], body)

    @staticmethod
    def _schedule(value: Any) -> str:
        return _text(value, "Schedule", SCHEDULE_MAX)

    async def add_task(self, name: str, body: dict) -> dict:
        bot = self.get(name)
        if bot["kind"] != "task":
            raise BotError("Basecamp bots have their one Basecamp check; add tasks to an AI task bot.")
        title = _text(body.get("title"), "Task name", TITLE_MAX)
        prompt = _text(body.get("prompt"), "What to do", PROMPT_MAX)
        schedule = self._schedule(body.get("schedule"))
        return self._view(name, await self._cron("POST", "/api/cron/jobs", name, {
            "name": job_name(name, title), "prompt": prompt, "schedule": schedule, "deliver": "local"}))

    async def update_job(self, name: str, job_id: str, body: dict) -> dict:
        self.get(name)
        job = self.job(name, job_id)
        updates: dict = {}
        if "schedule" in body:
            updates["schedule"] = self._schedule(body["schedule"])
        if "title" in body and not job["no_agent"]:
            updates["name"] = job_name(name, _text(body["title"], "Task name", TITLE_MAX))
        if "prompt" in body and not job["no_agent"]:
            updates["prompt"] = _text(body["prompt"], "What to do", PROMPT_MAX)
        if not updates:
            raise BotError("Nothing to change.")
        return self._view(name, await self._cron("PUT", f"/api/cron/jobs/{job_id}", name, {"updates": updates}))

    @staticmethod
    def _view(name: str, payload: dict) -> dict:
        return job_view(name, payload) if payload.get("id") else payload

    async def job_action(self, name: str, job_id: str, action: str) -> dict:
        self.get(name)
        job = self.job(name, job_id)
        if action == "pause":
            return self._view(name, await self._cron("POST", f"/api/cron/jobs/{job_id}/pause", name))
        if action == "resume":
            if job["paused_reason"] == SETUP_PAUSE and not self.basecamp_ready(name):
                raise BotError("Add the bot's config.toml and credentials.json first.", 409)
            return self._view(name, await self._cron("POST", f"/api/cron/jobs/{job_id}/resume", name))
        if action == "run":
            # Due now: the gateway's scheduler (60 s tick) runs it in the gateway, like any run.
            # The dashboard's own "trigger" would run it inside the dashboard process instead.
            if not job["enabled"]:
                raise BotError("Resume it first; a paused task doesn't run.", 409)
            return self._view(name, await self._cron("PUT", f"/api/cron/jobs/{job_id}", name, {"updates": {
                "next_run_at": now_iso(self.d.clock), "manual_run_at": now_iso(self.d.clock)}}))
        raise BotError("Unknown action.", 404)

    async def delete_job(self, name: str, job_id: str) -> dict:
        bot = self.get(name)
        job = self.job(name, job_id)
        if bot["kind"] == "basecamp" and job["title"] == BASECAMP_JOB:
            raise BotError("The Basecamp check is the bot's work; pause it, or delete the bot.", 409)
        return await self._cron("DELETE", f"/api/cron/jobs/{job_id}", name)

    def runs(self, name: str, job_id: str, limit: int = 10) -> list[dict]:
        self.get(name)
        self.job(name, job_id)
        return read_runs(self.home(name), job_id, max(1, min(int(limit), 50)))

    # ── bots ──────────────────────────────────────────────────────────────────
    async def create(self, body: dict, user: dict) -> dict:
        kind = body.get("kind")
        if kind not in KINDS:
            raise BotError("Pick a kind of bot: basecamp or task.")
        title = _text(body.get("title"), "Name", TITLE_MAX)
        name = _text(body.get("name") or slugify(title), "ID", 40)
        if not NAME_RE.match(name):
            raise BotError("The ID must start with a letter and use only lowercase letters, digits and dashes "
                           "(2 to 40 characters).")
        if name in RESERVED_NAMES:
            raise BotError(f"{name} is taken by Mercury itself; pick another ID.", 409)
        bot = {"name": name, "kind": kind, "title": title,
               "description": _text(body.get("description"), "Description", DESCRIPTION_MAX, required=False),
               "created_at": now_iso(self.d.clock), "created_by": (user.get("email") or "").lower(),
               "private": bool(body.get("private"))}
        task = None
        if kind == "task":
            bot["instructions"] = _text(body.get("instructions"), "Instructions", INSTRUCTIONS_MAX)
            if body.get("task"):
                task = body["task"] if isinstance(body["task"], dict) else {}
                _text(task.get("title"), "Task name", TITLE_MAX)
                _text(task.get("prompt"), "What to do", PROMPT_MAX)
                self._schedule(task.get("schedule"))
        async with self._lock:
            if (self.bot_dir(name) / "bot.json").exists() or self.home(name).exists():
                raise BotError(f"There is already a bot or Hermes profile called {name}.", 409)
            self.bot_dir(name).mkdir(parents=True, exist_ok=True)
            self._save(bot)
            try:
                await self.ensure(bot)
            except Exception as exc:
                shutil.rmtree(self.bot_dir(name), ignore_errors=True)
                raise BotError(f"Hermes could not create the bot's profile: {exc}", 500) from None
        if kind == "basecamp":
            await self._create_check_job(bot)
        elif task:
            await self.add_task(name, task)
        return self.detail(name)

    async def update(self, name: str, body: dict, user: Optional[dict] = None) -> dict:
        bot = self.get(name)
        if "private" in body:
            me = str((user or {}).get("email") or "").strip().lower()
            owner = bot_owner(bot)
            if owner and owner != me:
                raise BotError(f"Only the bot's owner ({owner}) can change who sees it.", 403)
            if not owner:
                bot["created_by"] = me  # an ownerless bot becomes the one who makes it private
            bot["private"] = bool(body["private"])
        if "title" in body:
            bot["title"] = _text(body["title"], "Name", TITLE_MAX)
        if "description" in body:
            bot["description"] = _text(body["description"], "Description", DESCRIPTION_MAX, required=False)
        if "instructions" in body:
            if bot["kind"] != "task":
                raise BotError("A Basecamp bot's instructions are in its config.toml.")
            bot["instructions"] = _text(body["instructions"], "Instructions", INSTRUCTIONS_MAX)
        self._save(bot)
        await self.ensure(bot)  # SOUL.md follows the new name and instructions
        return self.detail(name)

    async def delete(self, name: str) -> None:
        self.get(name)
        for job in self.jobs(name):
            await self._cron("DELETE", f"/api/cron/jobs/{job['id']}", name)
        await self.d.remove_profile(name)
        shutil.rmtree(self.bot_dir(name), ignore_errors=True)

    # ── Basecamp setup ────────────────────────────────────────────────────────
    def basecamp_ready(self, name: str) -> bool:
        folder = self.bot_dir(name)
        return (folder / "config.toml").is_file() and (folder / "credentials.json").is_file()

    def _basecamp(self, name: str) -> dict:
        bot = self.get(name)
        if bot["kind"] != "basecamp":
            raise BotError("That bot isn't a Basecamp bot.", 404)
        return bot

    async def set_basecamp_config(self, name: str, text: Any) -> dict:
        bot = self._basecamp(name)
        normalized = normalize_basecamp_config(text, self.bot_dir(name))
        settings = basecamp_settings(normalized, self.d.bots_src)
        _atomic_write(self.bot_dir(name) / "config.toml", normalized)
        if settings["persona"] and settings["persona"] != bot.get("persona"):
            bot["persona"] = settings["persona"]
            self._save(bot)
            await self.ensure(bot)
        await self._after_basecamp_setup(bot)
        return self.detail(name)

    async def set_basecamp_credentials(self, name: str, raw: Any) -> dict:
        bot = self._basecamp(name)
        data = parse_credentials(raw)
        _atomic_write(self.bot_dir(name) / "credentials.json", json.dumps(data, indent=1), private=True)
        await self._after_basecamp_setup(bot)
        return self.detail(name)

    async def _after_basecamp_setup(self, bot: dict) -> None:
        """Once both files are in, the check starts (unless an admin paused it on purpose)."""
        if not self.basecamp_ready(bot["name"]):
            return
        job = self._check_job(bot["name"])
        if job is None:
            await self._create_check_job(bot)
        elif not job["enabled"] and job["paused_reason"] == SETUP_PAUSE:
            await self._cron("POST", f"/api/cron/jobs/{job['id']}/resume", bot["name"])

    async def check_basecamp(self, name: str) -> dict:
        self._basecamp(name)
        if not self.basecamp_ready(name):
            raise BotError("Add the bot's config.toml and credentials.json first.", 409)
        try:
            return await asyncio.to_thread(basecamp_whoami, self.bot_dir(name), self.d.bots_src)
        except SystemExit as exc:
            raise BotError(str(exc.code).removeprefix("bcbot: "), 400) from None
        except Exception as exc:
            raise BotError(f"Basecamp didn't accept the bot's sign-in: {exc}", 502) from None

    # ── views ─────────────────────────────────────────────────────────────────
    def summary(self, bot: dict) -> dict:
        name, kind = bot["name"], bot["kind"]
        jobs = self.jobs(name)
        ready = self.basecamp_ready(name) if kind == "basecamp" else True
        view = {"name": name, "kind": kind, "title": bot["title"], "description": bot.get("description") or "",
                "created_at": bot.get("created_at"), "created_by": bot.get("created_by") or "",
                "owner": bot_owner(bot), "private": bool(bot.get("private")),
                "status": bot_status(kind, jobs, ready), "jobs": jobs}
        if kind == "basecamp":
            folder = self.bot_dir(name)
            queue = basecamp_queue(folder, limit=0)
            activity = read_activity(folder, limit=1)
            view.update(ready=ready, persona=bot.get("persona") or "", waiting=queue["waiting"],
                        pending=queue["pending"], last_activity=activity[0] if activity else None)
        return view

    def overview(self, viewer: Optional[str] = None) -> dict:
        bots = self.bots() if viewer is None else self.bots_for(viewer)
        return {"timezone": self.d.timezone, "bots": [self.summary(b) for b in bots]}

    def detail(self, name: str) -> dict:
        bot = self.get(name)
        view = self.summary(bot)
        folder = self.bot_dir(name)
        if bot["kind"] == "basecamp":
            try:
                config = (folder / "config.toml").read_text(encoding="utf-8")
            except OSError:
                config = ""
            settings = None
            if config:
                try:
                    settings = basecamp_settings(config, self.d.bots_src)
                except BotError as exc:
                    settings = {"error": str(exc)}
            view.update(config=config, settings=settings, credentials=credentials_view(folder),
                        activity=read_activity(folder), queue=basecamp_queue(folder))
        else:
            view.update(instructions=bot.get("instructions") or "",
                        runs={j["id"]: read_runs(self.home(name), j["id"], 3) for j in view["jobs"]})
        view["timezone"] = self.d.timezone
        return view


# ── HTTP API (/bots/api/...) ─────────────────────────────────────────────────
def _error(message: str, status: int) -> JSONResponse:
    return JSONResponse({"error": message}, status_code=status)


class BotsAPI:
    """Admin-only JSON API behind the /bots page."""

    def __init__(self, manager: BotManager, identity: Callable[[Request], Optional[dict]]):
        self.m = manager
        self.identity = identity

    def routes(self) -> list[Route]:
        base = "/bots/api/bots"
        return [
            Route(base, self.bots, methods=["GET", "POST"]),
            Route(base + "/{name}", self.bot, methods=["GET", "PATCH", "DELETE"]),
            Route(base + "/{name}/basecamp/config", self.basecamp_config, methods=["PUT"]),
            Route(base + "/{name}/basecamp/credentials", self.basecamp_credentials, methods=["PUT"]),
            Route(base + "/{name}/basecamp/check", self.basecamp_check, methods=["POST"]),
            Route(base + "/{name}/tasks", self.tasks, methods=["POST"]),
            Route(base + "/{name}/jobs/{job_id}", self.job, methods=["PATCH", "DELETE"]),
            Route(base + "/{name}/jobs/{job_id}/runs", self.job_runs, methods=["GET"]),
            Route(base + "/{name}/jobs/{job_id}/{action}", self.job_do, methods=["POST"]),
        ]

    def _admin(self, request: Request) -> tuple[Optional[dict], Optional[Response]]:
        user = self.identity(request)
        if user is None:
            return None, _error("Sign in again.", 401)
        if not user.get("admin"):
            return None, _error("Only admins can manage bots.", 403)
        return user, None

    @staticmethod
    async def _json(request: Request) -> tuple[dict, Optional[Response]]:
        # JSON only: with SameSite=Lax cookies this keeps other sites from posting here.
        if "application/json" not in request.headers.get("content-type", ""):
            return {}, _error("Send JSON.", 415)
        try:
            body = await request.json()
        except ValueError:
            return {}, _error("Invalid JSON.", 400)
        return (body, None) if isinstance(body, dict) else ({}, _error("Invalid JSON.", 400))

    async def _do(self, request: Request, work, *, body: bool = False, status: int = 200,
                  name: Optional[str] = None) -> Response:
        user, err = self._admin(request)
        if err:
            return err
        if name is not None:  # someone else's private bot doesn't exist for this admin
            try:
                self.m.get_for(name, user.get("email"))
            except BotError as exc:
                return _error(str(exc), exc.status)
        payload: dict = {}
        if body:
            payload, err = await self._json(request)
            if err:
                return err
        try:
            result = work(user, payload)
            if asyncio.iscoroutine(result):
                result = await result
        except BotError as exc:
            return _error(str(exc), exc.status)
        return JSONResponse(result if result is not None else {"ok": True}, status_code=status)

    async def bots(self, request: Request) -> Response:
        if request.method == "POST":
            return await self._do(request, lambda user, b: self.m.create(b, user), body=True, status=201)
        return await self._do(request, lambda user, b: self.m.overview(user.get("email")))

    async def bot(self, request: Request) -> Response:
        name = request.path_params["name"]
        if request.method == "PATCH":
            return await self._do(request, lambda user, b: self.m.update(name, b, user), body=True, name=name)
        if request.method == "DELETE":
            return await self._do(request, lambda user, b: self.m.delete(name), name=name)
        return await self._do(request, lambda user, b: self.m.detail(name), name=name)

    async def basecamp_config(self, request: Request) -> Response:
        name = request.path_params["name"]
        return await self._do(request, lambda user, b: self.m.set_basecamp_config(name, b.get("config")), body=True,
                              name=name)

    async def basecamp_credentials(self, request: Request) -> Response:
        # The body is the credentials.json file itself, sent as JSON.
        user, err = self._admin(request)
        if err:
            return err
        if "application/json" not in request.headers.get("content-type", ""):
            return _error("Send JSON.", 415)
        raw = await request.body()
        try:
            self.m.get_for(request.path_params["name"], user.get("email"))
            return JSONResponse(await self.m.set_basecamp_credentials(request.path_params["name"], raw))
        except BotError as exc:
            return _error(str(exc), exc.status)

    async def basecamp_check(self, request: Request) -> Response:
        name = request.path_params["name"]
        return await self._do(request, lambda user, b: self.m.check_basecamp(name), body=True, name=name)

    async def tasks(self, request: Request) -> Response:
        name = request.path_params["name"]
        return await self._do(request, lambda user, b: self.m.add_task(name, b), body=True, status=201, name=name)

    async def job(self, request: Request) -> Response:
        name, job_id = request.path_params["name"], request.path_params["job_id"]
        if request.method == "DELETE":
            return await self._do(request, lambda user, b: self.m.delete_job(name, job_id), name=name)
        return await self._do(request, lambda user, b: self.m.update_job(name, job_id, b), body=True, name=name)

    async def job_runs(self, request: Request) -> Response:
        name, job_id = request.path_params["name"], request.path_params["job_id"]
        try:
            limit = int(request.query_params.get("limit", "10"))
        except ValueError:
            limit = 10
        return await self._do(request, lambda user, b: {"runs": self.m.runs(name, job_id, limit),
                                                        "timezone": self.m.d.timezone}, name=name)

    async def job_do(self, request: Request) -> Response:
        p = request.path_params
        return await self._do(request, lambda user, b: self.m.job_action(p["name"], p["job_id"], p["action"]),
                              body=True, name=p["name"])
