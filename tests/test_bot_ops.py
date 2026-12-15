"""Mercury's bots from a conversation (mercury_bot_ops.py, the plugin's bots_tools.py):
admins' decisions on Basecamp drafts, pause/resume/run, reading Basecamp, the drafts
Mercury sends to Signal, and the loopback API the assistant's tools call. Basecamp,
Hermes and signal-cli are faked; every id, name and number is made up."""

from __future__ import annotations

import json
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
for p in (ROOT, ROOT / "tests"):
    if str(p) not in sys.path:
        sys.path.insert(0, str(p))

import httpx  # noqa: E402
from starlette.applications import Starlette  # noqa: E402

import mercury_bot_ops as ops  # noqa: E402
import mercury_bots as mb  # noqa: E402
import mercury_signal as ms  # noqa: E402
from hermes_plugins.surus_databricks import bots_tools  # noqa: E402
from hermes_plugins.surus_databricks.usage_log import EmailLookup  # noqa: E402
from mercury_chat import ChatStore  # noqa: E402
from test_bots import BOTS_SRC, CONFIG, CREDENTIALS, DATA_REFERENCE, TEMPLATES, FakeDashboard  # noqa: E402

ADMIN = "pat@example.org"
NOW = 1_797_000_000.0  # 2026-12-12


class FakeBasecamp:
    """The bits of bcbot's Client these features use."""

    def __init__(self):
        self.comments_posted: list[tuple] = []
        self.chat_lines_posted: list[tuple] = []
        self.fail = None

    def post_comment(self, bucket, rec_id, html):
        if self.fail:
            mb.load_bcbot(BOTS_SRC)
            import bcbot.api
            raise bcbot.api.ApiError(self.fail)
        self.comments_posted.append((bucket, rec_id, html))
        return {"app_url": f"https://3.basecamp.com/1234567/buckets/{bucket}/comments/9001"}

    def post_chat_line(self, bucket, chat, text):
        self.chat_lines_posted.append((bucket, chat, text))
        return {"id": len(self.chat_lines_posted)}

    def projects(self):
        return [{"id": 7654321, "name": "Ops Command Center", "description": "<div>Ops</div>"},
                {"id": 7654322, "name": "Work Requests", "description": ""}]

    def get_all(self, path, limit_pages=5):
        if "type=Todo" in path:
            return [{"type": "Todo", "title": "Order yard signs", "creator": {"name": "Sam Ortiz"},
                     "updated_at": "2026-12-11T15:00:00Z", "content": "", "completed": False, "due_on": "2026-12-15",
                     "assignees": [{"name": "Jordan Lee"}], "app_url": "https://3.basecamp.com/x/todos/1"}]
        if "type=Message" in path:
            return [{"type": "Message", "title": "Weekly status", "creator": {"name": "Jordan Lee"},
                     "updated_at": "2026-12-10T12:00:00Z", "content": "<p>Printer quote is <b>blocked</b>.</p>",
                     "app_url": "https://3.basecamp.com/x/messages/2"},
                    {"type": "Message", "title": "Old news", "creator": {"name": "Jordan Lee"},
                     "updated_at": "2026-10-01T12:00:00Z", "content": "old", "app_url": "https://3.basecamp.com/x/3"}]
        return []

    def recording(self, bucket, rec_id):
        return {"id": rec_id, "type": "Message", "title": "Weekly status", "creator": {"name": "Jordan Lee"},
                "created_at": "2026-12-10T12:00:00Z", "content": "<p>Printer quote is blocked.</p>", "comments_count": 1,
                "app_url": f"https://3.basecamp.com/1234567/buckets/{bucket}/messages/{rec_id}"}

    def comments(self, bucket, rec_id):
        return [{"created_at": "2026-12-10T13:00:00Z", "creator": {"name": "Sam Ortiz"}, "content": "<p>On it.</p>"}]

    def chat_lines(self, bucket, chat):
        return [{"id": 2, "created_at": "2026-12-11T09:01:00Z", "creator": {"name": "Sam"}, "content": "second"},
                {"id": 1, "created_at": "2026-12-11T09:00:00Z", "creator": {"name": "Jordan"}, "content": "first"}]


class Fixture(unittest.IsolatedAsyncioTestCase):
    """A Basecamp bot (CSP Bot) with one pending draft, and an AI task bot with two tasks."""

    async def asyncSetUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="bot-ops-")
        self.addCleanup(self.tmp.cleanup)
        root = Path(self.tmp.name)
        self.hermes_home = root / "hermes"
        self.dashboard = FakeDashboard(self.hermes_home)

        async def provision(bot, soul):
            (self.hermes_home / "profiles" / bot["name"]).mkdir(parents=True, exist_ok=True)

        async def remove(name):
            pass

        self.m = mb.BotManager(mb.BotsDeps(
            root=root / "bots", hermes_home=self.hermes_home, bots_src=BOTS_SRC, templates=TEMPLATES,
            data_reference=DATA_REFERENCE, dashboard=self.dashboard, provision=provision, remove_profile=remove))
        self.basecamp = FakeBasecamp()
        self.ops = ops.BotOps(self.m, basecamp_client=lambda cfg: self.basecamp, clock=lambda: NOW)
        admin = {"email": ADMIN, "admin": True}
        await self.m.create({"kind": "basecamp", "title": "CSP Bot", "name": "csp-bot"}, admin)
        await self.m.set_basecamp_config("csp-bot", CONFIG.replace("Test Bot", "CSP Bot"))
        await self.m.set_basecamp_credentials("csp-bot", CREDENTIALS)
        await self.m.create({"kind": "task", "title": "Signup Watch", "instructions": "Watch signups.",
                             "task": {"title": "Daily summary", "prompt": "Count signups.", "schedule": "0 8 * * *"}},
                            admin)
        await self.m.add_task("signup-watch", {"title": "Spike check", "prompt": "Look for spikes.",
                                               "schedule": "every 1h"})
        self.state = self.bcbot_state()
        self.draft_id = self.add_draft("comment:1", "Jordan Lee", "Can someone confirm the walk lists?",
                                       "Thanks, Jordan. The field lead will confirm by Friday.")

    def bcbot_state(self):
        mb.load_bcbot(BOTS_SRC)
        import bcbot.state
        state = bcbot.state.State(self.m.bot_dir("csp-bot") / "state.db")
        self.addCleanup(state.db.close)
        return state

    def add_draft(self, key, author, excerpt, body):
        self.state.add_item({"key": key, "source": "activity", "bucket_id": 7654321, "project": "Ops Command Center",
                             "author": author, "author_id": 5, "excerpt": excerpt,
                             "app_url": "https://3.basecamp.com/1234567/buckets/7654321/messages/42",
                             "reply_kind": "comment", "reply_to": 42, "created_at": "2026-12-11T10:00:00Z"})
        return self.state.add_draft(key, body)


class OpsTests(Fixture):
    async def test_bots_are_found_by_name_or_part_of_it(self):
        for ref in ("CSP Bot", "csp-bot", "csp", "CSP"):
            self.assertEqual(self.ops.resolve(ref)["name"], "csp-bot")
        self.assertEqual(self.ops.resolve("signup")["name"], "signup-watch")
        for ref in ("", "t", "nobody"):  # "t" is in both bots' names
            with self.assertRaises(mb.BotError):
                self.ops.resolve(ref)

    async def test_admins_see_the_bots_and_their_drafts(self):
        view = self.ops.overview()
        csp = next(b for b in view["bots"] if b["id"] == "csp-bot")
        self.assertEqual((csp["status"], csp["drafts_waiting"], csp["tasks"][0]["task"]), ("running", 1, "Basecamp check"))
        watch = next(b for b in view["bots"] if b["id"] == "signup-watch")
        self.assertEqual([t["task"] for t in watch["tasks"]], ["Daily summary", "Spike check"])
        [draft] = self.ops.drafts()["drafts_waiting"]
        self.assertEqual((draft["bot"], draft["draft"], draft["from"], draft["they_wrote"]),
                         ("CSP Bot", self.draft_id, "Jordan Lee", "Can someone confirm the walk lists?"))
        details = self.ops.details("signup watch")
        self.assertEqual((details["instructions"], details["tasks"][0]["what_to_do"]), ("Watch signups.", "Count signups."))
        self.assertEqual(self.ops.details("csp")["recent_drafts"][0]["status"], "pending")

    async def test_sending_a_draft_posts_it_and_tells_the_approval_chat(self):
        result = await self.ops.decide("CSP Bot", self.draft_id, "send", actor=ADMIN, via="Signal")
        self.assertEqual((result["done"], result["posted_reply"]),
                         ("posted", "https://3.basecamp.com/1234567/buckets/7654321/comments/9001"))
        [(bucket, rec_id, html)] = self.basecamp.comments_posted
        self.assertEqual((bucket, rec_id), (7654321, 42))
        self.assertIn("The field lead will confirm by Friday.", html)
        [(_b, chat, line)] = self.basecamp.chat_lines_posted
        self.assertEqual(chat, 222)  # the bot's approval chat in config.toml
        self.assertTrue(line.startswith(f"Posted #{self.draft_id} ✓ ({ADMIN} on Signal)"))
        self.assertEqual(self.state.draft(self.draft_id)["status"], "posted")
        self.assertEqual(self.state.draft(self.draft_id)["note"], f"approved by {ADMIN} on Signal")
        with self.assertRaises(mb.BotError) as ctx:  # e.g. already approved in Basecamp
            await self.ops.decide("CSP Bot", self.draft_id, "send", actor=ADMIN, via="Signal")
        self.assertEqual(ctx.exception.status, 409)
        self.assertEqual(self.ops.drafts()["drafts_waiting"], [])

    async def test_editing_and_skipping(self):
        second = self.add_draft("comment:2", "Sam Ortiz", "Is the printer quote in?", "Not yet.")
        with self.assertRaises(mb.BotError):
            await self.ops.decide("csp", self.draft_id, "edit", text="", actor=ADMIN, via="Signal")
        await self.ops.decide("csp", self.draft_id, "edit", text="Yes, all set for Saturday.", actor=ADMIN, via="Signal")
        self.assertIn("Yes, all set for Saturday.", self.basecamp.comments_posted[0][2])
        self.assertEqual(self.state.draft(self.draft_id)["body"], "Yes, all set for Saturday.")
        result = await self.ops.decide("csp", second, "skip", actor=ADMIN, via="Mercury chat")
        self.assertEqual(result["done"], "skipped")
        self.assertEqual(len(self.basecamp.comments_posted), 1)
        self.assertEqual(self.basecamp.chat_lines_posted[-1][2], f"Skipped #{second} ({ADMIN} on Mercury chat).")
        self.assertEqual(self.state.draft(second)["status"], "rejected")
        for bad in ({"draft": 999, "action": "send"}, {"draft": "x", "action": "send"}, {"draft": second, "action": "nuke"}):
            with self.assertRaises(mb.BotError):
                await self.ops.decide("csp", bad["draft"], bad["action"], actor=ADMIN, via="Signal")
        with self.assertRaises(mb.BotError):
            await self.ops.decide("signup", 1, "send", actor=ADMIN, via="Signal")  # not a Basecamp bot

    async def test_a_basecamp_failure_is_reported_and_the_draft_stays(self):
        self.basecamp.fail = "POST comments.json -> 403"
        with self.assertRaises(mb.BotError) as ctx:
            await self.ops.decide("csp", self.draft_id, "send", actor=ADMIN, via="Signal")
        self.assertEqual(ctx.exception.status, 502)
        self.assertIn("403", str(ctx.exception))
        self.assertEqual(self.state.draft(self.draft_id)["status"], "pending")

    async def test_pause_resume_and_run(self):
        result = await self.ops.control("csp", "pause")
        self.assertEqual(result["tasks"], ["Basecamp check"])
        self.assertFalse(self.m.jobs("csp-bot")[0]["enabled"])
        with self.assertRaises(mb.BotError):
            await self.ops.control("csp", "run")  # paused
        await self.ops.control("csp", "resume")
        await self.ops.control("csp", "run")
        self.assertIn("next_run_at", self.dashboard.calls[-1][3]["updates"])
        with self.assertRaises(mb.BotError) as ctx:
            await self.ops.control("signup", "run")  # two tasks: which?
        self.assertIn("Which task?", str(ctx.exception))
        result = await self.ops.control("signup", "run", task="spike")
        self.assertEqual(result["tasks"], ["Spike check"])
        result = await self.ops.control("signup", "pause")
        self.assertEqual(result["tasks"], ["Daily summary", "Spike check"])
        with self.assertRaises(mb.BotError):
            await self.ops.control("signup", "explode")

    async def test_reading_basecamp(self):
        projects = await self.ops.projects()
        self.assertEqual((projects["read_as"], [p["name"] for p in projects["projects"]]),
                         ("CSP Bot", ["Ops Command Center", "Work Requests"]))
        activity = await self.ops.activity("ops", days=7)
        self.assertEqual(activity["project"], "Ops Command Center")
        self.assertEqual([i["title"] for i in activity["items"]], ["Order yard signs", "Weekly status"])  # old one left out
        todo, message = activity["items"]
        self.assertEqual((todo["done"], todo["due"], todo["assigned_to"]), (False, "2026-12-15", ["Jordan Lee"]))
        self.assertEqual(message["text"], "Printer quote is blocked.")
        with self.assertRaises(mb.BotError):
            await self.ops.activity("nothing like it")
        thread = await self.ops.read("https://3.basecamp.com/1234567/buckets/7654321/messages/42#__recording_7")
        self.assertIn("Printer quote is blocked.", thread["text"])
        self.assertIn("Sam Ortiz: On it.", thread["text"])
        chat = await self.ops.read("https://3.basecamp.com/1234567/buckets/7654321/chats/55")
        self.assertTrue(chat["text"].index("first") < chat["text"].index("second"))
        with self.assertRaises(mb.BotError):
            await self.ops.read("https://example.com/not-basecamp")


class NotifierTests(Fixture):
    async def test_new_drafts_go_to_the_admins_on_signal(self):
        sent = []

        async def send(recipients, text):
            sent.append((recipients, text))

        recipients = ["+17735550111"]
        notifier = ops.DraftNotifier(self.m, send, lambda owner: recipients)
        self.assertEqual(await notifier.tick(), 0)  # first look: start from the newest draft, no replay
        second = self.add_draft("comment:2", "Sam Ortiz", "Is the printer quote in?", "Not yet; Friday.")
        self.assertEqual(await notifier.tick(), 1)
        [(to, text)] = sent
        self.assertEqual(to, recipients)
        self.assertIn(f"CSP Bot drafted a Basecamp reply (#{second})", text)
        self.assertIn("They wrote: Is the printer quote in?", text)
        self.assertIn(f'Reply "send CSP Bot {second}", "skip CSP Bot {second}", or "edit CSP Bot {second}: <new text>".', text)
        self.assertEqual(await notifier.tick(), 0)  # sent once
        recipients.clear()  # Signal off: no backlog builds up for later
        self.add_draft("comment:3", "Sam Ortiz", "Thanks!", "You're welcome.")
        self.assertEqual(await notifier.tick(), 0)
        recipients.append("+17735550111")
        self.assertEqual(await notifier.tick(), 0)

        async def broken(recipients, text):
            raise ms.SignalError("signal-cli didn't answer", 503)

        self.add_draft("comment:4", "Jordan Lee", "Any update?", "Friday.")
        failing = ops.DraftNotifier(self.m, broken, lambda owner: recipients)
        with self.assertRaises(ms.SignalError):
            await failing.tick()
        self.assertEqual(await notifier.tick(), 1)  # the mark didn't move, so it goes out once Signal works


class InternalApiTests(Fixture):
    def client(self, host="127.0.0.1"):
        api = ops.BotsInternalAPI(self.ops, lambda: "t0k3n", lambda e: e == ADMIN)
        return httpx.AsyncClient(transport=httpx.ASGITransport(app=Starlette(routes=api.routes()), client=(host, 1234)),
                                 base_url="http://127.0.0.1:8080")

    async def test_only_admins_through_the_gateway_get_in(self):
        good = {"Authorization": "Bearer t0k3n", "X-Mercury-Actor": ADMIN, "X-Mercury-Via": "Signal"}
        async with self.client() as c:
            self.assertEqual((await c.get("/internal/bots")).status_code, 401)
            self.assertEqual((await c.get("/internal/bots", headers={**good, "Authorization": "Bearer nope"})).status_code, 401)
            r = await c.get("/internal/bots", headers={**good, "X-Mercury-Actor": "+17735550188"})
            self.assertEqual(r.status_code, 403)
            self.assertIn("Only Mercury admins", r.json()["error"])
            r = await c.get("/internal/bots", headers=good)
            self.assertEqual((r.status_code, len(r.json()["bots"])), (200, 2))
            r = await c.get("/internal/bots/drafts", params={"bot": "csp"}, headers=good)
            self.assertEqual(r.json()["drafts_waiting"][0]["draft"], self.draft_id)
            r = await c.post("/internal/bots/decide", json={"bot": "csp", "draft": self.draft_id, "action": "send"},
                             headers=good)
            self.assertEqual((r.status_code, r.json()["done"]), (200, "posted"))
            self.assertIn(f"({ADMIN} on Signal)", self.basecamp.chat_lines_posted[-1][2])
            r = await c.post("/internal/bots/control", json={"bot": "nobody", "action": "pause"}, headers=good)
            self.assertEqual(r.status_code, 404)
            r = await c.get("/internal/basecamp/activity", params={"project": "work"}, headers=good)
            self.assertEqual((r.status_code, r.json()["project"]), (200, "Work Requests"))
        async with self.client(host="203.0.113.9") as c:  # from outside the container
            self.assertEqual((await c.get("/internal/bots", headers=good)).status_code, 404)


class PrivacyTests(Fixture):
    async def test_a_private_bot_is_its_owners_alone(self):
        other = "other.admin@example.org"
        await self.m.update("csp-bot", {"private": True}, {"email": ADMIN})
        self.assertNotIn("csp-bot", [b["id"] for b in self.ops.overview(other)["bots"]])
        self.assertIn("csp-bot", [b["id"] for b in self.ops.overview(ADMIN)["bots"]])
        with self.assertRaises(mb.BotError) as ctx:
            self.ops.resolve("csp", other)
        self.assertEqual(ctx.exception.status, 404)
        self.assertEqual(self.ops.drafts(viewer=other)["drafts_waiting"], [])
        self.assertEqual(len(self.ops.drafts(viewer=ADMIN)["drafts_waiting"]), 1)
        with self.assertRaises(mb.BotError):
            await self.ops.decide("csp", self.draft_id, "send", actor=other, via="Signal")
        self.assertEqual(self.basecamp.comments_posted, [])
        with self.assertRaises(mb.BotError):
            await self.ops.control("csp", "pause", viewer=other)
        with self.assertRaises(mb.BotError) as ctx:  # the only Basecamp sign-in is the owner's own
            await self.ops.projects(viewer=other)
        self.assertEqual(ctx.exception.status, 409)
        self.assertEqual((await self.ops.projects(viewer=ADMIN))["read_as"], "CSP Bot")
        # With a shared Basecamp bot too, questions are read through it unless the owner names theirs.
        await self.m.create({"kind": "basecamp", "title": "Team Desk"}, {"email": ADMIN})
        await self.m.set_basecamp_config("team-desk", CONFIG)
        await self.m.set_basecamp_credentials("team-desk", CREDENTIALS)
        self.assertEqual((await self.ops.projects(viewer=ADMIN))["read_as"], "Team Desk")
        self.assertEqual((await self.ops.projects("csp", viewer=ADMIN))["read_as"], "CSP Bot")
        self.assertEqual((await self.ops.projects(viewer=other))["read_as"], "Team Desk")
        # Its drafts go to the owner only.
        asked = []

        async def send(recipients, text):
            pass

        await ops.DraftNotifier(self.m, send, lambda owner: asked.append(owner) or []).tick()
        self.assertEqual(sorted(asked, key=str), [None, ADMIN])  # Team Desk: the admins; CSP Bot: its owner
        api = ops.BotsInternalAPI(self.ops, lambda: "t0k3n", lambda e: e in (ADMIN, other))
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=Starlette(routes=api.routes())),
                                     base_url="http://127.0.0.1:8080") as c:
            r = await c.get("/internal/bots", headers={"Authorization": "Bearer t0k3n", "X-Mercury-Actor": other})
            self.assertNotIn("csp-bot", [b["id"] for b in r.json()["bots"]])


class ToolTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="bot-tools-")
        self.addCleanup(self.tmp.cleanup)
        self.store = ChatStore(Path(self.tmp.name) / "chats.sqlite3")
        self.store.link_contact("signal", "+17735550111", ADMIN, name="Pat")
        self.seen = []

        def handler(request: httpx.Request) -> httpx.Response:
            self.seen.append(request)
            if request.headers["x-mercury-actor"] != ADMIN:
                return httpx.Response(403, json={"error": "Only Mercury admins can use the bots."})
            return httpx.Response(200, json={"ok": True, "path": request.url.path,
                                             "body": json.loads(request.content or b"{}")})

        self.handlers = bots_tools.make_handlers(EmailLookup(self.store.path), transport=httpx.MockTransport(handler))
        self.env = {"MERCURY_INTERNAL_URL": "http://127.0.0.1:8080", "MERCURY_INTERNAL_TOKEN": "t0k3n"}

    def test_the_tools_act_for_the_signal_sender_an_admin_linked(self):
        from unittest.mock import patch
        with patch.dict("os.environ", self.env):
            bots_tools.remember_sender(session_id="s-1", sender_id="+17735550111", platform="signal")
            out = self.handlers["basecamp_draft_decision"]({"bot": "CSP Bot", "draft": 12, "action": "send"},
                                                           session_id="s-1")
            data = json.loads(out)
            self.assertEqual((data["path"], data["body"]["draft"], data["body"]["action"]),
                             ("/internal/bots/decide", 12, "send"))
            request = self.seen[-1]
            self.assertEqual((request.headers["authorization"], request.headers["x-mercury-via"]),
                             ("Bearer t0k3n", "Signal"))
            bots_tools.remember_sender(session_id="s-2", sender_id="+17735550199", platform="signal")
            out = self.handlers["mercury_bots"]({}, session_id="s-2")
            self.assertTrue(out.startswith("ERROR: Only Mercury admins"))  # an unlinked number: refused before asking
            self.assertEqual(len(self.seen), 1)
        self.assertTrue(self.handlers["mercury_bots"]({}, session_id="s-1").startswith("ERROR:"))  # not configured
        self.assertTrue(set(bots_tools.SCHEMAS) == set(self.handlers))


class SignalRecipientTests(unittest.IsolatedAsyncioTestCase):
    async def test_only_admins_with_a_linked_number_get_drafts(self):
        from test_signal import FakeDaemon, FakeHermesCLI, FakeRPC
        tmp = tempfile.TemporaryDirectory(prefix="signal-admins-")
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        pairing = root / "staff" / "platforms" / "pairing"
        pairing.mkdir(parents=True)
        (pairing / "signal-approved.json").write_text(json.dumps({
            "+17735550111": {"user_name": "Pat"}, "+17735550122": {"user_name": "Sam"},
            "+17735550133": {"user_name": "No email"}}), encoding="utf-8")
        store = ChatStore(root / "chats.sqlite3")
        store.link_contact("signal", "+17735550111", ADMIN)
        store.link_contact("signal", "+17735550122", "sam@example.org")
        rpc = FakeRPC()

        async def apply():
            pass

        m = ms.SignalManager(ms.SignalDeps(state_path=root / "state.json", profile_home=root / "staff",
                                           daemon=FakeDaemon(), rpc=rpc, store=store, hermes_cli=FakeHermesCLI(pairing),
                                           apply=apply, email_allowed=lambda e: True))
        is_admin = lambda e: e == ADMIN  # noqa: E731
        self.assertEqual(m.admin_recipients(is_admin), [])  # no number registered yet
        (root / "state.json").write_text(json.dumps({"account": "+13125550123", "enabled": True}), encoding="utf-8")
        self.assertEqual(m.admin_recipients(is_admin), ["+17735550111"])
        self.assertEqual(m.admin_recipients(lambda e: True, only="sam@example.org"), ["+17735550122"])
        await m.send(["+17735550111"], "hello")
        self.assertEqual(rpc.calls[-1], ("send", {"account": "+13125550123", "recipient": ["+17735550111"],
                                                  "message": "hello"}))


if __name__ == "__main__":
    unittest.main()
