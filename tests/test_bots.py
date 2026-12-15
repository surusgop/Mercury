"""Mercury's bots (mercury_bots.py, bots/): Hermes profiles that run scheduled jobs on
their own. Hermes is faked: the dashboard's cron API is emulated on each profile's
cron/jobs.json, and profiles are plain folders. The Basecamp check script runs the
real vendored bcbot (with every Basecamp source off, so nothing reaches the network)
and a stand-in bcbot for the failure paths. All ids and names here are made up."""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import tempfile
import textwrap
import unittest
import uuid
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import httpx  # noqa: E402
from starlette.applications import Starlette  # noqa: E402

import mercury_bots as mb  # noqa: E402
from hermes_plugins.surus_databricks.usage_log import EmailLookup  # noqa: E402

BOTS_SRC = ROOT / "bots"
TEMPLATES = ROOT / "templates" / "agents" / "bots"
DATA_REFERENCE = ROOT / "templates" / "agents" / "staff" / "prompt.txt"

CONFIG = textwrap.dedent('''\
    # A made-up bot for the tests.
    account_id = 1234567
    user_agent = "Mercury tests (https://mercury.example)"
    credentials = "~/.config/basecamp-bot/test-bot/credentials.json"
    state_db = "~/.local/share/basecamp-bot/test-bot/state.db"
    token_env = "BASECAMP_TOKEN"
    persona = "Test Bot"
    voice = "Plain and short."
    context = """
    You answer questions about the test project.
    """

    [sources]
    mentions = true
    pings = true
    activity = [7654321]

    [approval]
    chat = "https://3.basecamp.com/1234567/buckets/111/chats/222"
    approvers = [333]

    [llm]
    provider = "openrouter"
    model = "example/model-1"
    ''')
QUIET_CONFIG = textwrap.dedent('''\
    account_id = 1234567
    user_agent = "Mercury tests (https://mercury.example)"
    persona = "Quiet Bot"

    [sources]
    mentions = false
    pings = false

    [llm]
    provider = ""
    ''')
CREDENTIALS = json.dumps({"access_token": "access-x", "refresh_token": "refresh-x", "client_id": "client-x",
                          "client_secret": "secret-x", "redirect_uri": "http://localhost:8765/callback",
                          "expires_at": 4102444800, "extra": "dropped"})


def parse_schedule(text: str) -> dict:
    if m := re.fullmatch(r"every (\d+)([mh])", text):
        minutes = int(m.group(1)) * (60 if m.group(2) == "h" else 1)
        return {"kind": "interval", "minutes": minutes, "display": text}
    if re.fullmatch(r"\d{1,2} \d{1,2} \* \* (\*|1-5|[0-6])", text):
        return {"kind": "cron", "expr": text, "display": text}
    raise ValueError(f"Invalid schedule '{text}'")


class FakeDashboard:
    """The Hermes dashboard's cron API, on each profile's cron/jobs.json."""

    def __init__(self, hermes_home: Path):
        self.home = hermes_home
        self.calls: list[tuple] = []
        self.down = False

    def _store(self, profile: str) -> Path:
        return self.home / "profiles" / profile / "cron" / "jobs.json"

    def _load(self, profile: str) -> list[dict]:
        try:
            return json.loads(self._store(profile).read_text(encoding="utf-8"))["jobs"]
        except OSError:
            return []

    def _save(self, profile: str, jobs: list[dict]) -> None:
        self._store(profile).parent.mkdir(parents=True, exist_ok=True)
        self._store(profile).write_text(json.dumps({"jobs": jobs}), encoding="utf-8")

    async def __call__(self, method, path, params=None, body=None):
        self.calls.append((method, path, (params or {}).get("profile"), body))
        if self.down:
            raise httpx.ConnectError("connection refused")
        profile = params["profile"]
        jobs = self._load(profile)
        m = re.fullmatch(r"/api/cron/jobs(?:/([0-9a-f]+))?(?:/(pause|resume))?", path)
        if not m:
            return 404, {"detail": "Not Found"}
        job_id, action = m.groups()
        if method == "POST" and not job_id:
            try:
                schedule = parse_schedule(body["schedule"])
            except ValueError as exc:
                return 400, {"detail": str(exc)}
            paused = bool(body.get("paused"))
            job = {"id": uuid.uuid4().hex[:12], "name": body["name"], "prompt": body.get("prompt", ""),
                   "schedule": schedule, "schedule_display": schedule["display"], "no_agent": body.get("no_agent", False),
                   "script": body.get("script"), "enabled": not paused, "state": "paused" if paused else "scheduled",
                   "paused_reason": body.get("paused_reason"), "last_status": None,
                   "next_run_at": "2026-12-03T15:00:00-06:00", "repeat": {"times": None, "completed": 0}}
            jobs.append(job)
            self._save(profile, jobs)
            return 200, job
        job = next((j for j in jobs if j["id"] == job_id), None)
        if job is None:
            return 404, {"detail": "Job not found"}
        if method == "POST" and action == "pause":
            job.update(enabled=False, state="paused", paused_reason=None)
        elif method == "POST" and action == "resume":
            job.update(enabled=True, state="scheduled", paused_reason=None)
        elif method == "PUT":
            updates = dict(body["updates"])
            if "schedule" in updates:
                try:
                    updates["schedule"] = parse_schedule(updates["schedule"])
                except ValueError as exc:
                    return 400, {"detail": str(exc)}
                updates["schedule_display"] = updates["schedule"]["display"]
            job.update(updates)
        elif method == "DELETE":
            jobs.remove(job)
            self._save(profile, jobs)
            return 200, {"ok": True}
        else:
            return 405, {"detail": "Method Not Allowed"}
        self._save(profile, jobs)
        return 200, job


class TempDir(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="bots-")
        self.addCleanup(self.tmp.cleanup)
        self.dir = Path(self.tmp.name)


class ManagerTests(TempDir):
    def setUp(self):
        super().setUp()
        self.hermes_home = self.dir / "hermes"
        self.dashboard = FakeDashboard(self.hermes_home)
        self.provisioned: list[tuple[str, str]] = []
        self.removed: list[str] = []

        async def provision(bot, soul):
            home = self.hermes_home / "profiles" / bot["name"]
            home.mkdir(parents=True, exist_ok=True)
            (home / "config.yaml").write_text("model: {}\n", encoding="utf-8")
            (home / "SOUL.md").write_text(soul, encoding="utf-8")
            self.provisioned.append((bot["name"], soul))

        async def remove_profile(name):
            self.removed.append(name)

        self.m = mb.BotManager(mb.BotsDeps(
            root=self.dir / "mercury" / "bots", hermes_home=self.hermes_home, bots_src=BOTS_SRC,
            templates=TEMPLATES, data_reference=DATA_REFERENCE, dashboard=self.dashboard,
            provision=provision, remove_profile=remove_profile, clock=lambda: 1_796_000_000.0))
        self.admin = {"email": "admin@example.org", "admin": True}

    async def basecamp_bot(self, name="test-bot"):
        return await self.m.create({"kind": "basecamp", "title": "Test Bot", "name": name}, self.admin)

    async def test_a_basecamp_bot_waits_for_its_settings_then_checks_every_minute(self):
        bot = await self.basecamp_bot()
        self.assertEqual((bot["status"], bot["ready"]), ("setup", False))
        [job] = bot["jobs"]
        self.assertEqual((job["title"], job["schedule"], job["enabled"], job["paused_reason"], job["no_agent"]),
                         ("Basecamp check", "every 1m", False, mb.SETUP_PAUSE, True))
        created = self.dashboard.calls[0]
        self.assertEqual((created[0], created[2], created[3]["name"], created[3]["script"]),
                         ("POST", "test-bot", "[bot:test-bot] Basecamp check", "basecamp_tick.py"))
        script = (self.hermes_home / "profiles" / "test-bot" / "scripts" / "basecamp_tick.py").read_text(encoding="utf-8")
        self.assertIn(json.dumps(str(self.m.bot_dir("test-bot"))), script)
        self.assertIn(json.dumps(str(BOTS_SRC)), script)
        self.assertNotIn("__BOT_DIR__", script)
        with self.assertRaises(mb.BotError) as ctx:
            await self.m.job_action("test-bot", job["id"], "resume")
        self.assertEqual(ctx.exception.status, 409)

        bot = await self.m.set_basecamp_config("test-bot", CONFIG)
        self.assertEqual(bot["status"], "setup")  # still no sign-in
        bot = await self.m.set_basecamp_credentials("test-bot", CREDENTIALS.encode())
        self.assertEqual((bot["status"], bot["ready"], bot["jobs"][0]["enabled"]), ("running", True, True))
        self.assertEqual(self.dashboard.calls[-1][:2], ("POST", f"/api/cron/jobs/{job['id']}/resume"))
        self.assertEqual(bot["settings"]["watching"], ["mentions", "pings", "all activity in project 7654321"])
        self.assertEqual((bot["settings"]["persona"], bot["settings"]["approvers"]), ("Test Bot", 1))
        self.assertEqual(bot["credentials"], {"present": True, "access_expires_at": 4102444800, "refreshable": True})
        saved = json.loads((self.m.bot_dir("test-bot") / "credentials.json").read_text(encoding="utf-8"))
        self.assertNotIn("extra", saved)
        self.assertIn("You are Test Bot, a Basecamp bot", self.provisioned[-1][1])  # SOUL follows the persona

    async def test_an_admin_pause_survives_new_settings(self):
        bot = await self.basecamp_bot()
        job_id = bot["jobs"][0]["id"]
        await self.m.set_basecamp_config("test-bot", CONFIG)
        await self.m.set_basecamp_credentials("test-bot", CREDENTIALS)
        await self.m.job_action("test-bot", job_id, "pause")
        bot = await self.m.set_basecamp_config("test-bot", CONFIG.replace("Plain and short.", "Warmer."))
        self.assertEqual((bot["status"], bot["jobs"][0]["enabled"]), ("paused", False))
        with self.assertRaises(mb.BotError):
            await self.m.job_action("test-bot", job_id, "run")  # a paused check doesn't run
        await self.m.job_action("test-bot", job_id, "resume")
        await self.m.job_action("test-bot", job_id, "run")
        method, path, _profile, body = self.dashboard.calls[-1]
        self.assertEqual((method, path), ("PUT", f"/api/cron/jobs/{job_id}"))
        self.assertEqual(body["updates"]["next_run_at"], "2026-11-30T00:53:20Z")
        with self.assertRaises(mb.BotError) as ctx:
            await self.m.delete_job("test-bot", job_id)
        self.assertEqual(ctx.exception.status, 409)
        bot = await self.m.update_job("test-bot", job_id, {"schedule": "every 5m", "title": "ignored"})
        self.assertEqual((bot["schedule"], bot["title"]), ("every 5m", "Basecamp check"))

    async def test_an_ai_task_bot_runs_its_tasks_with_databricks(self):
        bot = await self.m.create({"kind": "task", "title": "Signup Watch", "instructions": "Watch new signups.",
                                   "task": {"title": "Daily summary", "prompt": "Count yesterday's signups.",
                                            "schedule": "0 8 * * 1-5"}}, self.admin)
        self.assertEqual((bot["name"], bot["status"], bot["created_by"]), ("signup-watch", "running", "admin@example.org"))
        [job] = bot["jobs"]
        self.assertEqual((job["title"], job["prompt"], job["expr"], job["no_agent"]),
                         ("Daily summary", "Count yesterday's signups.", "0 8 * * 1-5", False))
        soul = self.provisioned[-1][1]
        self.assertTrue(soul.startswith("You are Signup Watch, a Mercury bot"))
        for part in ("## Your job\n\nWatch new signups.", "execute_python", "## Reference: Surus data",
                     "illinois.deltatables.vcs_gold"):
            self.assertIn(part, soul)
        added = await self.m.add_task("signup-watch", {"title": "Hourly check", "prompt": "Look for spikes.",
                                                       "schedule": "every 1h"})
        self.assertEqual((added["title"], self.dashboard.calls[-1][3]["name"]),
                         ("Hourly check", "[bot:signup-watch] Hourly check"))
        with self.assertRaises(mb.BotError) as ctx:
            await self.m.add_task("signup-watch", {"title": "Bad", "prompt": "x", "schedule": "whenever"})
        self.assertIn("Invalid schedule", str(ctx.exception))
        await self.m.update_job("signup-watch", added["id"], {"title": "Spike check", "prompt": "Look harder."})
        await self.m.update("signup-watch", {"instructions": "Watch signups and volunteers."})
        self.assertIn("Watch signups and volunteers.", self.provisioned[-1][1])
        await self.m.delete_job("signup-watch", added["id"])
        self.assertEqual([j["title"] for j in self.m.jobs("signup-watch")], ["Daily summary"])

    async def test_results_and_failures_show_on_the_bot(self):
        bot = await self.m.create({"kind": "task", "title": "Reporter", "instructions": "Report.",
                                   "task": {"title": "Report", "prompt": "Say hi.", "schedule": "every 1h"}},
                                  self.admin)
        job_id = bot["jobs"][0]["id"]
        out = self.hermes_home / "profiles" / "reporter" / "cron" / "output" / job_id
        out.mkdir(parents=True)
        (out / "2026-12-03_08-00-05.md").write_text(
            "# Cron Job: [bot:reporter] Report\n\n**Run Time:** 2026-12-03 08:00:05\n\n## Prompt\n\nSay hi.\n\n"
            "## Response\n\n**Hi.** 3 new signups.\n", encoding="utf-8")
        (out / "2026-12-03_09-00-04.md").write_text(
            "# Cron Job: [bot:reporter] Report\n\n## Response\n\nNothing new.\n", encoding="utf-8")
        (out / "notes.txt").write_text("not a run", encoding="utf-8")
        runs = self.m.detail("reporter")["runs"][job_id]
        self.assertEqual([(r["at"], r["text"]) for r in runs],
                         [("2026-12-03 09:00", "Nothing new."), ("2026-12-03 08:00", "**Hi.** 3 new signups.")])
        store = self.dashboard._load("reporter")
        store[0].update(last_status="error", last_error="RuntimeError: cluster did not start")
        self.dashboard._save("reporter", store)
        view = self.m.overview()
        self.assertEqual(view["timezone"], "America/Chicago")
        self.assertEqual((view["bots"][0]["status"], view["bots"][0]["jobs"][0]["last_error"]),
                         ("failing", "RuntimeError: cluster did not start"))
        with self.assertRaises(mb.BotError) as ctx:
            self.m.runs("reporter", "0000aaaa", 5)  # only the bot's own jobs, never another path
        self.assertEqual(ctx.exception.status, 404)

    async def test_names_kinds_and_inputs_are_checked(self):
        cases = [
            ({"kind": "robot", "title": "X"}, "Pick a kind"),
            ({"kind": "task", "title": "Staff", "name": "staff", "instructions": "x"}, "taken by Mercury"),
            ({"kind": "task", "title": "X", "name": "Bad Name", "instructions": "x"}, "The ID must start"),
            ({"kind": "task", "title": "No instructions"}, "Instructions is required"),
            ({"kind": "task", "title": "Bad task", "instructions": "x", "task": {"title": "T", "prompt": ""}},
             "What to do is required"),
        ]
        for body, message in cases:
            with self.assertRaises(mb.BotError) as ctx:
                await self.m.create(body, self.admin)
            self.assertIn(message, str(ctx.exception))
        await self.basecamp_bot()
        with self.assertRaises(mb.BotError) as ctx:
            await self.basecamp_bot()
        self.assertEqual(ctx.exception.status, 409)
        with self.assertRaises(mb.BotError):
            await self.m.add_task("test-bot", {"title": "T", "prompt": "p", "schedule": "every 1h"})
        for bad in ("{", json.dumps({"access_token": "a"}), "[1]"):
            with self.assertRaises(mb.BotError):
                await self.m.set_basecamp_credentials("test-bot", bad)
        with self.assertRaises(mb.BotError) as ctx:
            await self.m.set_basecamp_config("test-bot", CONFIG + "\nsurprise = 1\n")
        self.assertIn("unknown config keys", str(ctx.exception))
        with self.assertRaises(mb.BotError) as ctx:
            self.m.get("../staff")
        self.assertEqual(ctx.exception.status, 404)

    async def test_deleting_a_bot_removes_its_jobs_profile_and_files(self):
        await self.basecamp_bot()
        await self.m.set_basecamp_credentials("test-bot", CREDENTIALS)
        self.dashboard.down = True
        with self.assertRaises(mb.BotError) as ctx:
            await self.m.delete("test-bot")
        self.assertEqual(ctx.exception.status, 503)
        self.assertTrue(self.m.bot_dir("test-bot").exists())  # nothing removed while Hermes can't answer
        self.dashboard.down = False
        await self.m.delete("test-bot")
        self.assertEqual(self.removed, ["test-bot"])
        self.assertFalse(self.m.bot_dir("test-bot").exists())
        self.assertEqual(self.dashboard._load("test-bot"), [])
        self.assertEqual(self.m.overview()["bots"], [])

    async def test_startup_reasserts_profiles_and_restores_a_missing_check(self):
        await self.basecamp_bot()
        self.dashboard._save("test-bot", [])  # e.g. deleted on the Hermes dashboard
        self.provisioned.clear()
        self.assertEqual(await self.m.ensure_all(), ["test-bot"])
        self.assertEqual([n for n, _ in self.provisioned], ["test-bot"])
        await self.m.ensure_jobs()
        self.assertEqual([j["title"] for j in self.m.jobs("test-bot")], ["Basecamp check"])


class BasecampConfigTests(unittest.TestCase):
    def test_uploaded_paths_are_replaced_by_the_bots_own(self):
        bot_dir = Path("/data/.mercury/bots/test-bot")
        text = mb.normalize_basecamp_config(CONFIG, bot_dir)
        again = mb.normalize_basecamp_config(text, bot_dir)
        self.assertEqual(text, again)  # saving twice changes nothing
        self.assertEqual(text.count("# Set by Mercury"), 1)
        import tomllib
        parsed = tomllib.loads(text)
        self.assertEqual((parsed["credentials"], parsed["state_db"], parsed["token_env"]),
                         (str(bot_dir / "credentials.json"), str(bot_dir / "state.db"), ""))
        self.assertEqual(parsed["sources"]["activity"], [7654321])
        with self.assertRaises(mb.BotError):
            mb.normalize_basecamp_config("account_id = [", bot_dir)
        with self.assertRaises(mb.BotError):
            mb.normalize_basecamp_config("  ", bot_dir)

    def test_settings_point_out_what_will_not_work(self):
        settings = mb.basecamp_settings(mb.normalize_basecamp_config(QUIET_CONFIG, Path("/x")), BOTS_SRC)
        self.assertEqual((settings["watching"], settings["approval_chat"], settings["model"]), ([], False, ""))
        self.assertEqual(len(settings["warnings"]), 2)
        self.assertIn("No approval chat", settings["warnings"][0])
        settings = mb.basecamp_settings(mb.normalize_basecamp_config(
            CONFIG.replace('provider = "openrouter"', 'provider = "claude"'), Path("/x")), BOTS_SRC)
        self.assertIn("Drafting uses claude", settings["warnings"][0])

    def test_run_documents(self):
        self.assertEqual(mb.run_text("# Cron Job: x\n\n**Mode:** no_agent (script)\n\n---\n\n{\"new\": {}}\n"),
                         '{"new": {}}')
        self.assertEqual(mb.run_text("# Cron Job: x\n\n## Prompt\n\nask\n\n## Response\n\nanswer\n"), "answer")


class TickScriptTests(unittest.TestCase):
    """bots/basecamp_tick.py as Hermes runs it: a script in the bot's profile."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="tick-")
        self.addCleanup(self.tmp.cleanup)
        root = Path(self.tmp.name)
        self.profile, self.bot_dir = root / "profiles" / "test-bot", root / "bots" / "test-bot"
        (self.profile / "scripts").mkdir(parents=True)
        self.bot_dir.mkdir(parents=True)
        (self.profile / ".env").write_text('API_SERVER_KEY=x\nOPENROUTER_API_KEY="sk-or-test-key"\n', encoding="utf-8")
        self.fake = root / "fake-bcbot"
        (self.fake / "bcbot").mkdir(parents=True)
        (self.fake / "bcbot" / "__init__.py").write_text("", encoding="utf-8")
        (self.fake / "bcbot" / "cli.py").write_text(textwrap.dedent('''\
            import json, os, sys
            def main(argv):
                if os.environ.get("FAKE_BCBOT") == "boom":
                    raise RuntimeError("Basecamp answered 401")
                print("draft for comment:9 failed once, retried", file=sys.stderr)
                print(json.dumps({"new": {"mention": 1}, "drafted": 1, "requested": 1, "decisions": 0,
                                  "args": argv, "key": os.environ.get("OPENROUTER_API_KEY")}))
            '''), encoding="utf-8")

    def install(self, bcbot_parent: Path) -> Path:
        m = mb.BotManager.__new__(mb.BotManager)
        m.d = mb.BotsDeps(root=self.bot_dir.parent, hermes_home=self.profile.parents[1], bots_src=BOTS_SRC,
                          templates=TEMPLATES, data_reference=DATA_REFERENCE, dashboard=None, provision=None,
                          remove_profile=None)
        path = m.write_tick_script({"name": "test-bot", "kind": "basecamp"})
        if bcbot_parent != BOTS_SRC:
            path.write_text(path.read_text(encoding="utf-8").replace(json.dumps(str(BOTS_SRC)),
                                                                     json.dumps(str(bcbot_parent))), encoding="utf-8")
        return path

    def run_script(self, path: Path, **env):
        clean = {k: v for k, v in os.environ.items() if k not in ("OPENROUTER_API_KEY", "BASECAMP_TOKEN")}
        return subprocess.run([sys.executable, str(path)], capture_output=True, text=True, timeout=60,
                              env={**clean, **env}, cwd=str(path.parent))

    def activity(self) -> list[dict]:
        return mb.read_activity(self.bot_dir)

    def test_it_waits_for_its_files(self):
        result = self.run_script(self.install(self.fake))
        self.assertEqual(result.returncode, 2)
        self.assertIn("Not set up yet: add this bot's config.toml", result.stderr)

    def test_a_check_that_did_something_is_recorded(self):
        (self.bot_dir / "config.toml").write_text("x", encoding="utf-8")
        (self.bot_dir / "credentials.json").write_text("{}", encoding="utf-8")
        script = self.install(self.fake)
        result = self.run_script(script)
        self.assertEqual(result.returncode, 0, result.stderr)
        summary = json.loads(result.stdout.strip().splitlines()[-1])
        self.assertEqual(summary["args"], ["--config", str(self.bot_dir / "config.toml"), "run"])
        self.assertEqual(summary["key"], "sk-or-test-key")  # the profile's key, for drafting
        [entry] = self.activity()
        self.assertEqual((entry["new"], entry["drafted"], entry["notes"]),
                         ({"mention": 1}, 1, ["draft for comment:9 failed once, retried"]))
        result = self.run_script(script, FAKE_BCBOT="boom")
        self.assertEqual(result.returncode, 1)
        self.assertIn("RuntimeError: Basecamp answered 401", result.stderr)
        self.assertNotIn("Traceback", result.stderr)
        self.assertEqual(self.activity()[0]["error"], "RuntimeError: Basecamp answered 401")

    def test_the_real_bcbot_runs_a_quiet_check(self):
        """Mercury's copy of bcbot end to end, with every Basecamp source off (no network)."""
        (self.bot_dir / "config.toml").write_text(mb.normalize_basecamp_config(QUIET_CONFIG, self.bot_dir),
                                                  encoding="utf-8")
        (self.bot_dir / "credentials.json").write_text(CREDENTIALS, encoding="utf-8")
        result = self.run_script(self.install(BOTS_SRC))
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(json.loads(result.stdout.strip().splitlines()[-1]), {"new": {}})
        self.assertTrue((self.bot_dir / "state.db").is_file())
        self.assertEqual(self.activity(), [])  # a quiet check leaves no activity entry
        self.assertEqual(mb.basecamp_queue(self.bot_dir), {"waiting": 0, "pending": 0, "drafts": []})


class ApiTests(TempDir):
    def setUp(self):
        super().setUp()
        hermes_home = self.dir / "hermes"

        async def provision(bot, soul):
            (hermes_home / "profiles" / bot["name"]).mkdir(parents=True, exist_ok=True)

        async def remove_profile(name):
            pass

        self.manager = mb.BotManager(mb.BotsDeps(
            root=self.dir / "bots", hermes_home=hermes_home, bots_src=BOTS_SRC, templates=TEMPLATES,
            data_reference=DATA_REFERENCE, dashboard=FakeDashboard(hermes_home), provision=provision,
            remove_profile=remove_profile))
        users = {"admin": {"email": "admin@example.org", "admin": True},
                 "admin2": {"email": "other.admin@example.org", "admin": True},
                 "staff": {"email": "staff@example.org", "admin": False}}
        api = mb.BotsAPI(self.manager, lambda request: users.get(request.headers.get("x-user", "")))
        self.app = Starlette(routes=api.routes())

    def client(self):
        return httpx.AsyncClient(transport=httpx.ASGITransport(app=self.app), base_url="https://mercury.example")

    async def test_only_admins_manage_bots(self):
        admin, staff = {"x-user": "admin"}, {"x-user": "staff"}
        async with self.client() as c:
            self.assertEqual((await c.get("/bots/api/bots")).status_code, 401)
            self.assertEqual((await c.get("/bots/api/bots", headers=staff)).status_code, 403)
            self.assertEqual((await c.post("/bots/api/bots", json={}, headers=staff)).status_code, 403)
            self.assertEqual((await c.post("/bots/api/bots", content="kind=task", headers=admin)).status_code, 415)
            r = await c.post("/bots/api/bots", json={"kind": "basecamp", "title": "Desk Bot"}, headers=admin)
            self.assertEqual(r.status_code, 201, r.text)
            self.assertEqual(r.json()["name"], "desk-bot")
            r = await c.put("/bots/api/bots/desk-bot/basecamp/credentials", content=CREDENTIALS,
                            headers={**admin, "content-type": "application/json"})
            self.assertEqual((r.status_code, r.json()["credentials"]["present"]), (200, True))
            self.assertNotIn("secret-x", r.text)
            r = await c.put("/bots/api/bots/desk-bot/basecamp/config", json={"config": CONFIG}, headers=admin)
            self.assertEqual((r.status_code, r.json()["status"]), (200, "running"))
            self.assertNotIn("secret-x", (await c.get("/bots/api/bots/desk-bot", headers=admin)).text)
            job_id = r.json()["jobs"][0]["id"]
            self.assertEqual((await c.post(f"/bots/api/bots/desk-bot/jobs/{job_id}/pause", headers=admin)).status_code, 415)
            r = await c.post(f"/bots/api/bots/desk-bot/jobs/{job_id}/pause", json={}, headers=admin)
            self.assertEqual((r.status_code, r.json()["enabled"]), (200, False))
            self.assertEqual((await c.post(f"/bots/api/bots/desk-bot/jobs/{job_id}/explode", json={},
                                           headers=admin)).status_code, 404)
            self.assertEqual((await c.get("/bots/api/bots/nope", headers=admin)).status_code, 404)
            r = await c.get(f"/bots/api/bots/desk-bot/jobs/{job_id}/runs", headers=admin)
            self.assertEqual(r.json()["runs"], [])
            self.assertEqual((await c.delete("/bots/api/bots/desk-bot", headers=staff)).status_code, 403)
            self.assertEqual((await c.delete("/bots/api/bots/desk-bot", headers=admin)).status_code, 200)
            self.assertEqual((await c.get("/bots/api/bots", headers=admin)).json()["bots"], [])


    async def test_a_private_bot_is_its_owners_alone(self):
        mine, other = {"x-user": "admin"}, {"x-user": "admin2"}
        async with self.client() as c:
            r = await c.post("/bots/api/bots", json={"kind": "basecamp", "title": "My Inbox", "private": True},
                             headers=mine)
            self.assertEqual((r.status_code, r.json()["private"], r.json()["owner"]), (201, True, "admin@example.org"))
            await c.post("/bots/api/bots", json={"kind": "basecamp", "title": "Team Desk"}, headers=mine)
            listed = (await c.get("/bots/api/bots", headers=other)).json()["bots"]
            self.assertEqual([b["name"] for b in listed], ["team-desk"])
            self.assertEqual(sorted(b["name"] for b in (await c.get("/bots/api/bots", headers=mine)).json()["bots"]),
                             ["my-inbox", "team-desk"])
            job_id = self.manager.jobs("my-inbox")[0]["id"]
            for method, path, kw in (
                    ("GET", "/bots/api/bots/my-inbox", {}),
                    ("PATCH", "/bots/api/bots/my-inbox", {"json": {"private": False}}),
                    ("DELETE", "/bots/api/bots/my-inbox", {}),
                    ("PUT", "/bots/api/bots/my-inbox/basecamp/config", {"json": {"config": CONFIG}}),
                    ("PUT", "/bots/api/bots/my-inbox/basecamp/credentials",
                     {"content": CREDENTIALS, "headers": {"content-type": "application/json"}}),
                    ("POST", f"/bots/api/bots/my-inbox/jobs/{job_id}/run", {"json": {}}),
                    ("GET", f"/bots/api/bots/my-inbox/jobs/{job_id}/runs", {})):
                headers = {**other, **kw.pop("headers", {})}
                r = await c.request(method, path, headers=headers, **kw)
                self.assertEqual(r.status_code, 404, (method, path, r.text))  # it doesn't exist for them
            r = await c.patch("/bots/api/bots/team-desk", json={"private": True}, headers=other)
            self.assertEqual(r.status_code, 403)  # someone else's bot
            self.assertIn("Only the bot's owner", r.json()["error"])
            r = await c.patch("/bots/api/bots/my-inbox", json={"private": False}, headers=mine)
            self.assertEqual((r.status_code, r.json()["private"]), (200, False))
            listed = (await c.get("/bots/api/bots", headers=other)).json()["bots"]
            self.assertEqual(sorted(b["name"] for b in listed), ["my-inbox", "team-desk"])


class UsageLogTests(unittest.TestCase):
    def test_a_bots_runs_are_logged_as_the_bot(self):
        self.assertEqual(EmailLookup(None, default="bot:signup-watch")("cron_abc_123"), "bot:signup-watch")
        self.assertEqual(EmailLookup(None)("cron_abc_123"), "unknown")


if __name__ == "__main__":
    unittest.main()
