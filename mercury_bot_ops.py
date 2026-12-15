"""Mercury's bots from a conversation: what admins can do with them through the staff
assistant, on Signal or in the web chat, and the drafts Mercury sends them on Signal.

- BotOps: the bots' status and activity, the Basecamp drafts waiting for approval, a
  decision on one (send / skip / edit, posted through bcbot like an approval in the
  Basecamp approval chat), pause / resume / run, and reading Basecamp (projects,
  recent activity, a thread) through a Basecamp bot's sign-in. Read-only, apart from
  the decisions and the controls.
- BotsInternalAPI: the loopback API (/internal/...) the assistant's tools call
  (hermes_plugins/surus_databricks/bots_tools.py). Mercury hands the gateway a token
  (MERCURY_INTERNAL_TOKEN); each call carries it and the email of the person the tool
  acts for, and only Mercury admins get through.
- DraftNotifier: every new Basecamp draft goes to the admins whose Signal number is
  linked to their email, ending with "send <bot> <n>" / "skip <bot> <n>" /
  "edit <bot> <n>: …", which the assistant carries out with its tools. The Basecamp
  approval chat keeps working; whichever answer comes first wins.
"""

from __future__ import annotations

import asyncio
import json
import re
import secrets
import sqlite3
import time
from contextlib import closing, contextmanager
from datetime import datetime
from pathlib import Path
from typing import Any, Awaitable, Callable, Optional
from urllib.parse import quote

from starlette.requests import Request
from starlette.responses import JSONResponse, Response
from starlette.routing import Route

from mercury_bots import BotError, BotManager, bot_owner, load_bcbot, read_activity, read_runs

DECISIONS = ("send", "skip", "edit")
CONTROLS = ("pause", "resume", "run")
ACTIVITY_KINDS = ("Message", "Comment", "Todo", "Kanban::Card", "Document", "Schedule::Entry")
READ_MAX = 12_000
EDIT_MAX = 8_000


def clip(text: Any, limit: int) -> str:
    text = " ".join(str(text or "").split())
    return text if len(text) <= limit else text[:limit - 1] + "…"


def read_drafts(bot_dir: Path, status: Optional[str] = "pending") -> list[dict]:
    """bcbot's drafts with their item (state.db, read-only), oldest first."""
    path = bot_dir / "state.db"
    if not path.is_file():
        return []
    sql = ("SELECT d.id, d.status, d.body, d.created_at, d.posted_url, d.note, i.project, i.author, i.source,"
           " i.excerpt, i.app_url FROM drafts d JOIN items i ON i.key = d.item_key")
    try:
        with closing(sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=2)) as db:
            db.row_factory = sqlite3.Row
            rows = (db.execute(sql + " WHERE d.status = ? ORDER BY d.id", (status,)) if status
                    else db.execute(sql + " ORDER BY d.id")).fetchall()
    except sqlite3.Error:
        return []
    return [dict(r) for r in rows]


def max_draft_id(bot_dir: Path) -> int:
    drafts = read_drafts(bot_dir, None)
    return max((d["id"] for d in drafts), default=0)


@contextmanager
def bot_lock(state_db: Path, timeout_s: float = 60.0):
    """bcbot's own lock (state.lock beside state.db): a decision never runs inside a
    Basecamp check, so a draft can't be posted twice."""
    try:
        import fcntl
    except ImportError:  # Windows test hosts; Mercury runs on Linux
        yield
        return
    handle = open(state_db.with_suffix(".lock"), "w")
    deadline = time.monotonic() + timeout_s
    try:
        while True:
            try:
                fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                if time.monotonic() > deadline:
                    raise BotError("The bot is in the middle of a Basecamp check; try again in a minute.", 409)
                time.sleep(1.0)
        yield
    finally:
        handle.close()


def parse_when(value: Any) -> Optional[float]:
    try:
        return datetime.fromisoformat(str(value).replace("Z", "+00:00")).timestamp()
    except (TypeError, ValueError):
        return None


def draft_card(title: str, d: dict) -> str:
    """The Signal message for a new draft."""
    ref = f"{title} {d['id']}"
    return (f"{title} drafted a Basecamp reply (#{d['id']})\n"
            f"{d.get('project') or 'Basecamp'} · {d.get('source') or 'item'} from {d.get('author') or 'someone'}\n\n"
            f"They wrote: {clip(d.get('excerpt'), 500)}\n\n"
            f"Draft: {clip(d.get('body'), 1500)}\n\n"
            f"{d.get('app_url') or ''}\n\n"
            f"Reply \"send {ref}\", \"skip {ref}\", or \"edit {ref}: <new text>\".")


class BotOps:
    def __init__(self, manager: BotManager, *, basecamp_client: Optional[Callable[[Any], Any]] = None,
                 clock: Callable[[], float] = time.time):
        self.m = manager
        self._client_factory = basecamp_client
        self.clock = clock

    # ── which bot ─────────────────────────────────────────────────────────────
    def resolve(self, ref: Any, viewer: Optional[str] = None) -> dict:
        """A bot by its id or name, whole or in part ("CSP Bot", "csp-bot", "csp"), among
        those the viewer may see (someone else's private bot doesn't exist for them)."""
        bots = self.m.bots() if viewer is None else self.m.bots_for(viewer)
        names = ", ".join(b["title"] for b in bots) or "none"
        wanted = str(ref or "").strip().lower()
        if not wanted:
            raise BotError(f"Say which bot. Bots: {names}.")
        exact = [b for b in bots if wanted in (b["name"], b["title"].lower())]
        if len(exact) == 1:
            return exact[0]
        partial = [b for b in bots if wanted in b["name"] or wanted in b["title"].lower()]
        if len(partial) == 1:
            return partial[0]
        raise BotError(f"No single bot matches {str(ref)!r}. Bots: {names}.", 404)

    def _bcbot(self, bot: dict):
        if bot["kind"] != "basecamp":
            raise BotError(f"{bot['title']} isn't a Basecamp bot.")
        if not self.m.basecamp_ready(bot["name"]):
            raise BotError(f"{bot['title']} isn't set up yet (no config.toml or credentials.json).", 409)
        config, api = load_bcbot(self.m.d.bots_src)
        cfg = config.load(self.m.bot_dir(bot["name"]) / "config.toml")
        client = self._client_factory(cfg) if self._client_factory else api.Client(cfg)
        return cfg, client

    # ── status ────────────────────────────────────────────────────────────────
    @staticmethod
    def _job(j: dict) -> dict:
        return {"task": j["title"], "schedule": j["schedule"], "on": j["enabled"],
                "paused_because": j["paused_reason"] if not j["enabled"] else None,
                "last_run": j["last_run_at"], "last_result": j["last_status"],
                "last_error": clip(j["last_error"], 300) or None, "next_run": j["next_run_at"] if j["enabled"] else None}

    def overview(self, viewer: Optional[str] = None) -> dict:
        out = []
        for bot in (self.m.bots() if viewer is None else self.m.bots_for(viewer)):
            s = self.m.summary(bot)
            item = {"bot": bot["title"], "id": bot["name"], "kind": "Basecamp bot" if bot["kind"] == "basecamp"
                    else "AI task bot", "private": bool(bot.get("private")), "status": s["status"],
                    "tasks": [self._job(j) for j in s["jobs"]]}
            if bot["kind"] == "basecamp":
                item.update(drafts_waiting=s["pending"], items_not_drafted_yet=s["waiting"],
                            last_activity=s["last_activity"])
            out.append(item)
        return {"timezone": self.m.d.timezone, "bots": out}

    def details(self, ref: Any, viewer: Optional[str] = None) -> dict:
        bot = self.resolve(ref, viewer)
        s = self.m.summary(bot)
        out = {"bot": bot["title"], "id": bot["name"], "status": s["status"], "description": bot.get("description") or "",
               "tasks": [self._job(j) for j in s["jobs"]]}
        if bot["kind"] == "basecamp":
            folder = self.m.bot_dir(bot["name"])
            out["activity"] = read_activity(folder, limit=15)
            out["recent_drafts"] = [self._draft(bot, d) for d in read_drafts(folder, None)[-10:]][::-1]
        else:
            out["instructions"] = bot.get("instructions") or ""
            home = self.m.home(bot["name"])
            for task, j in zip(out["tasks"], s["jobs"]):
                task["what_to_do"] = j["prompt"]
                task["latest_results"] = [{"at": r["at"], "result": r["text"][:2000]} for r in read_runs(home, j["id"], 2)]
        return out

    # ── drafts ────────────────────────────────────────────────────────────────
    @staticmethod
    def _draft(bot: dict, d: dict) -> dict:
        return {"bot": bot["title"], "draft": d["id"], "status": d["status"], "project": d["project"],
                "from": d["author"], "source": d["source"], "they_wrote": clip(d["excerpt"], 600),
                "draft_text": clip(d["body"], 2000), "drafted_at": d["created_at"], "link": d["app_url"],
                "posted_reply": d.get("posted_url"), "note": d.get("note")}

    def drafts(self, ref: Any = None, viewer: Optional[str] = None) -> dict:
        visible = self.m.bots() if viewer is None else self.m.bots_for(viewer)
        bots = [self.resolve(ref, viewer)] if ref else [b for b in visible if b["kind"] == "basecamp"]
        out = []
        for bot in bots:
            if bot["kind"] == "basecamp":
                out += [self._draft(bot, d) for d in read_drafts(self.m.bot_dir(bot["name"]))]
        return {"drafts_waiting": out}

    async def decide(self, ref: Any, draft_id: Any, action: str, *, text: str = "", actor: str, via: str,
                     force: bool = False) -> dict:
        bot = self.resolve(ref, actor)
        if action not in DECISIONS:
            raise BotError("The decision is send, skip or edit.")
        try:
            draft_id = int(draft_id)
        except (TypeError, ValueError):
            raise BotError("Give the draft's number.") from None
        text = str(text or "").strip()
        if action == "edit" and not text:
            raise BotError("Give the new text for the edited reply.")
        if len(text) > EDIT_MAX:
            raise BotError(f"An edited reply is limited to {EDIT_MAX:,} characters.")
        cfg, client = self._bcbot(bot)

        def work() -> dict:
            import bcbot.api as api
            import bcbot.cli as cli
            import bcbot.state as state_mod
            state = state_mod.State(cfg.state_db)
            try:
                with bot_lock(cfg.state_db):
                    d = state.draft(draft_id)
                    if not d:
                        raise BotError(f"{bot['title']} has no draft #{draft_id}.", 404)
                    if d["status"] != "pending":
                        raise BotError(f"{bot['title']}'s draft #{draft_id} is {d['status']} already.", 409)
                    who = f"{actor} on {via}"
                    url = None
                    if action == "skip":
                        state.decide(draft_id, "rejected", note=f"skipped by {who}")
                        line = f"Skipped #{draft_id} ({who})."
                    else:
                        try:
                            url = cli.post_draft(cfg, client, state, draft_id, text if action == "edit" else None,
                                                 force=force, approver=who)
                        except api.ApiError:  # Basecamp refused (a RuntimeError too): reported below
                            raise
                        except RuntimeError as exc:  # stale or no longer pending
                            raise BotError(str(exc), 409) from None
                        line = f"Posted #{draft_id} ✓ ({who}) {url or ''}".strip()
                    if cfg.approval.bucket_chat:  # the approvers in Basecamp see it was handled
                        try:
                            client.post_chat_line(*cfg.approval.bucket_chat, line)
                        except Exception:
                            pass
                    return {"bot": bot["title"], "draft": draft_id, "done": "skipped" if action == "skip" else "posted",
                            "posted_reply": url}
            except BotError:
                raise
            except Exception as exc:  # Basecamp refused or the sign-in failed
                raise BotError(f"Basecamp didn't take it: {type(exc).__name__}: {exc}", 502) from None
            finally:
                state.db.close()

        return await asyncio.to_thread(work)

    # ── pause / resume / run ─────────────────────────────────────────────────
    async def control(self, ref: Any, action: str, task: Any = None, viewer: Optional[str] = None) -> dict:
        bot = self.resolve(ref, viewer)
        if action not in CONTROLS:
            raise BotError("The action is pause, resume or run.")
        jobs = self.m.jobs(bot["name"])
        if not jobs:
            raise BotError(f"{bot['title']} has no scheduled tasks.", 404)
        wanted = str(task or "").strip().lower()
        if wanted:
            chosen = [j for j in jobs if wanted in j["title"].lower()]
            if not chosen:
                raise BotError(f"{bot['title']} has no task matching {task!r}: "
                               f"{', '.join(j['title'] for j in jobs)}.", 404)
        elif action == "run" and len(jobs) > 1:
            raise BotError(f"Which task? {bot['title']} has {', '.join(j['title'] for j in jobs)}.")
        else:
            chosen = jobs
        done = []
        for job in chosen:
            await self.m.job_action(bot["name"], job["id"], action)
            done.append(job["title"])
        return {"bot": bot["title"], "action": action, "tasks": done,
                "note": "It runs within a minute." if action == "run" else ""}

    # ── reading Basecamp ─────────────────────────────────────────────────────
    def _reader(self, ref: Any = None, viewer: Optional[str] = None):
        visible = self.m.bots() if viewer is None else self.m.bots_for(viewer)
        ready = [b for b in visible if b["kind"] == "basecamp" and self.m.basecamp_ready(b["name"])]
        if not ready:
            raise BotError("No Basecamp bot is set up, so there's no Basecamp sign-in to read with.", 409)
        # Unless one is named, read as a shared bot: a private bot is someone's own account.
        shared = [b for b in ready if not b.get("private")]
        bot = self.resolve(ref, viewer) if ref else (shared or ready)[0]
        cfg, client = self._bcbot(bot)
        return bot, client

    @staticmethod
    def _project(client, ref: Any) -> dict:
        projects = client.projects()
        wanted = str(ref or "").strip().lower()
        exact = [p for p in projects if wanted in (str(p.get("id")), str(p.get("name", "")).lower())]
        partial = [p for p in projects if wanted and wanted in str(p.get("name", "")).lower()]
        found = exact if len(exact) == 1 else partial
        if len(found) != 1:
            names = ", ".join(p.get("name", "") for p in (partial or projects)[:30])
            raise BotError(f"No single project matches {str(ref)!r}. Projects: {names}.", 404)
        return found[0]

    async def projects(self, ref: Any = None, viewer: Optional[str] = None) -> dict:
        def work():
            from bcbot.text import html_to_text
            bot, client = self._reader(ref, viewer)
            return {"read_as": bot["title"], "projects": [
                {"id": p.get("id"), "name": p.get("name"), "about": clip(html_to_text(p.get("description")), 200)}
                for p in client.projects()]}
        return await asyncio.to_thread(self._safely, work)

    async def activity(self, project: Any, days: Any = 7, ref: Any = None, limit: int = 40,
                       viewer: Optional[str] = None) -> dict:
        try:
            days = max(1, min(int(days or 7), 90))
        except (TypeError, ValueError):
            days = 7

        def work():
            from bcbot.text import html_to_text
            bot, client = self._reader(ref, viewer)
            p = self._project(client, project)
            since = self.clock() - days * 86400
            items = []
            for kind in ACTIVITY_KINDS:
                recs = client.get_all(f"projects/recordings.json?type={quote(kind)}&bucket={p['id']}"
                                      "&sort=updated_at&direction=desc", limit_pages=2)
                for r in recs:
                    when = parse_when(r.get("updated_at") or r.get("created_at"))
                    if when is None or when < since:
                        continue
                    item = {"type": r.get("type"), "title": r.get("title") or (r.get("parent") or {}).get("title"),
                            "by": (r.get("creator") or {}).get("name"), "updated_at": r.get("updated_at"),
                            "text": clip(html_to_text(r.get("content") or r.get("description")), 500),
                            "link": r.get("app_url")}
                    if r.get("type") == "Todo":
                        item.update(done=bool(r.get("completed")), due=r.get("due_on"),
                                    assigned_to=[a.get("name") for a in r.get("assignees") or []])
                    items.append(item)
            items.sort(key=lambda i: parse_when(i["updated_at"]) or 0, reverse=True)
            return {"read_as": bot["title"], "project": p.get("name"), "days": days, "items": items[:limit],
                    "more": max(0, len(items) - limit)}
        return await asyncio.to_thread(self._safely, work)

    async def read(self, url: Any, ref: Any = None, viewer: Optional[str] = None) -> dict:
        url = str(url or "")
        m = re.search(r"/buckets/(\d+)/((?:[a-z_]+/)+)(\d+)", url)
        if not m:
            raise BotError("Give a Basecamp link (…/buckets/<project>/<kind>/<id>).")
        bucket, kind, rec_id = int(m.group(1)), m.group(2), int(m.group(3))

        def work():
            from bcbot.text import html_to_text
            bot, client = self._reader(ref, viewer)
            if kind.startswith("chats/"):
                lines = sorted(client.chat_lines(bucket, rec_id), key=lambda l: l["id"])[-40:]
                text = "\n".join(f"[{(l.get('created_at') or '')[:16]}] {(l.get('creator') or {}).get('name')}: "
                                 f"{html_to_text(l.get('content'))}" for l in lines)
                return {"read_as": bot["title"], "type": "Campfire", "text": text[:READ_MAX]}
            rec = client.recording(bucket, rec_id)
            parts = [f"{rec.get('type')}: {rec.get('title') or ''} (by {(rec.get('creator') or {}).get('name')}, "
                     f"{(rec.get('created_at') or '')[:16]})", html_to_text(rec.get("content") or rec.get("description"))]
            if rec.get("comments_count"):
                for cm in client.comments(bucket, rec_id)[-30:]:
                    parts.append(f"[{(cm.get('created_at') or '')[:16]}] {(cm.get('creator') or {}).get('name')}: "
                                 f"{html_to_text(cm.get('content'))}")
            text = "\n\n".join(p for p in parts if p)
            return {"read_as": bot["title"], "type": rec.get("type"), "title": rec.get("title"),
                    "link": rec.get("app_url"), "text": text[:READ_MAX], "cut_short": len(text) > READ_MAX}
        return await asyncio.to_thread(self._safely, work)

    @staticmethod
    def _safely(work):
        try:
            return work()
        except BotError:
            raise
        except Exception as exc:
            raise BotError(f"Basecamp didn't answer: {type(exc).__name__}: {exc}", 502) from None


# ── drafts to Signal ──────────────────────────────────────────────────────────
class DraftNotifier:
    """Sends each new Basecamp draft to the admins on Signal. A per-bot mark
    (signal-notified.json) remembers the last draft sent; a bot seen for the first time
    starts from its newest draft, so turning this on never replays old ones."""

    def __init__(self, manager: BotManager, send: Callable[[list[str], str], Awaitable[None]],
                 recipients: Callable[[Optional[str]], list[str]], *, interval_s: float = 30.0,
                 log: Callable[[str], None] = lambda line: print(line, flush=True)):
        self.m = manager
        self.send = send
        self.recipients = recipients
        self.interval_s = interval_s
        self.log = log
        self._last_error = ""

    def _mark_path(self, name: str) -> Path:
        return self.m.bot_dir(name) / "signal-notified.json"

    def _mark(self, name: str) -> Optional[int]:
        try:
            value = json.loads(self._mark_path(name).read_text(encoding="utf-8")).get("notified")
        except (OSError, ValueError, AttributeError):
            return None
        return value if isinstance(value, int) else None

    def _set_mark(self, name: str, value: int) -> None:
        self._mark_path(name).write_text(json.dumps({"notified": value}) + "\n", encoding="utf-8")

    async def tick(self) -> int:
        """recipients(owner): the admins' Signal ids, or only the owner's for a private bot."""
        sent = 0
        for bot in self.m.bots():
            if bot["kind"] != "basecamp":
                continue
            recipients = self.recipients(bot_owner(bot) if bot.get("private") else None)
            folder = self.m.bot_dir(bot["name"])
            mark = self._mark(bot["name"])
            if mark is None:
                self._set_mark(bot["name"], max_draft_id(folder))
                continue
            for d in read_drafts(folder):
                if d["id"] <= mark:
                    continue
                if recipients:  # nobody to tell (Signal off): move on without a backlog for later
                    await self.send(recipients, draft_card(bot["title"], d))
                    sent += 1
                mark = d["id"]
                self._set_mark(bot["name"], mark)
        return sent

    async def run(self) -> None:
        while True:
            try:
                await self.tick()
                self._last_error = ""
            except Exception as exc:  # e.g. signal-cli down: keep the mark, try again next round
                message = f"{type(exc).__name__}: {exc}"
                if message != self._last_error:
                    self.log(f"[bots] could not send drafts to Signal: {message}")
                    self._last_error = message
            await asyncio.sleep(self.interval_s)


# ── the loopback API the assistant's tools call ──────────────────────────────
def _error(message: str, status: int) -> JSONResponse:
    return JSONResponse({"error": message}, status_code=status)


class BotsInternalAPI:
    def __init__(self, ops: BotOps, token: Callable[[], str], is_admin: Callable[[str], bool]):
        self.ops = ops
        self.token = token
        self.is_admin = is_admin

    def routes(self) -> list[Route]:
        return [
            Route("/internal/bots", self.wrap(lambda a, q, b: self.ops.overview(a["email"])), methods=["GET"]),
            Route("/internal/bots/details", self.wrap(lambda a, q, b: self.ops.details(q.get("bot"), a["email"])),
                  methods=["GET"]),
            Route("/internal/bots/drafts", self.wrap(lambda a, q, b: self.ops.drafts(q.get("bot"), a["email"])),
                  methods=["GET"]),
            Route("/internal/bots/decide", self.wrap(lambda a, q, b: self.ops.decide(
                b.get("bot"), b.get("draft"), str(b.get("action") or ""), text=str(b.get("text") or ""),
                actor=a["email"], via=a["via"], force=bool(b.get("force")))), methods=["POST"]),
            Route("/internal/bots/control", self.wrap(lambda a, q, b: self.ops.control(
                b.get("bot"), str(b.get("action") or ""), b.get("task"), a["email"])), methods=["POST"]),
            Route("/internal/basecamp/projects", self.wrap(lambda a, q, b: self.ops.projects(q.get("bot"), a["email"])),
                  methods=["GET"]),
            Route("/internal/basecamp/activity", self.wrap(lambda a, q, b: self.ops.activity(
                q.get("project"), q.get("days") or 7, q.get("bot"), viewer=a["email"])), methods=["GET"]),
            Route("/internal/basecamp/read", self.wrap(lambda a, q, b: self.ops.read(
                q.get("url"), q.get("bot"), a["email"])), methods=["GET"]),
        ]

    def _actor(self, request: Request) -> tuple[Optional[dict], Optional[Response]]:
        # Loopback only (the gateway runs in the same container), and the token besides.
        if request.client is not None and request.client.host not in ("127.0.0.1", "::1", "localhost"):
            return None, _error("Not found.", 404)
        expected = self.token()
        given = request.headers.get("authorization", "").removeprefix("Bearer ").strip()
        if not expected or not secrets.compare_digest(given.encode(), expected.encode()):
            return None, _error("Not allowed.", 401)
        email = request.headers.get("x-mercury-actor", "").strip().lower()
        if not email or "@" not in email or not self.is_admin(email):
            who = email or "someone Mercury doesn't know"
            return None, _error(f"Only Mercury admins can use the bots ({who} isn't one).", 403)
        return {"email": email, "via": clip(request.headers.get("x-mercury-via") or "Mercury", 40)}, None

    def wrap(self, work):
        async def handler(request: Request) -> Response:
            actor, err = self._actor(request)
            if err:
                return err
            body: dict = {}
            if request.method == "POST":
                try:
                    body = await request.json()
                except ValueError:
                    return _error("Invalid JSON.", 400)
                if not isinstance(body, dict):
                    return _error("Invalid JSON.", 400)
            try:
                result = work(actor, request.query_params, body)
                if asyncio.iscoroutine(result):
                    result = await result
            except BotError as exc:
                return _error(str(exc), exc.status)
            return JSONResponse(result)
        return handler
