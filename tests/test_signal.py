"""Signal for Mercury (mercury_signal.py): registering the number through signal-cli's
JSON-RPC, pairing approvals in the staff profile with an email per person, and the
admin-only API. signal-cli and the Hermes CLI are faked. Numbers are made up
(555 numbers)."""

from __future__ import annotations

import json
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import httpx  # noqa: E402
from starlette.applications import Starlette  # noqa: E402

import mercury_signal as ms  # noqa: E402
from mercury_chat import ChatStore  # noqa: E402
from hermes_plugins.surus_databricks.usage_log import EmailLookup  # noqa: E402

NUMBER = "+13125550123"
PERSON = "+17735550188"
NOW = 1_797_000_000.0


class FakeRPC:
    def __init__(self):
        self.calls: list[tuple[str, dict]] = []
        self.fail: dict[str, str] = {}

    async def check(self):
        return True

    async def call(self, method, params=None, *, timeout=90.0):
        if method != "version":  # the status view asks for it on every refresh
            self.calls.append((method, params or {}))
        if method in self.fail:
            raise ms.SignalError(f"Signal: {self.fail[method]}")
        return {"version": "0.14.11"} if method == "version" else {}


class FakeDaemon:
    url = "http://127.0.0.1:8686"

    def __init__(self):
        self.started = 0

    def available(self):
        return True

    async def start(self):
        self.started += 1
        return True

    def status(self):
        return {"installed": True, "running": self.started > 0, "restarts": 0, "last_exit": None, "log": []}


class FakeHermesCLI:
    """`hermes -p staff pairing approve|revoke signal ...`, acting on the pairing files."""

    def __init__(self, pairing_dir: Path):
        self.dir = pairing_dir
        self.calls: list[tuple] = []
        self.rc = 0

    def _load(self, name):
        try:
            return json.loads((self.dir / name).read_text(encoding="utf-8"))
        except OSError:
            return {}

    async def __call__(self, *args):
        self.calls.append(args)
        if self.rc:
            return self.rc, "Error: platform locked out"
        action, platform, target = args[3], args[4], args[5]
        pending, approved = self._load(f"{platform}-pending.json"), self._load(f"{platform}-approved.json")
        if action == "approve":
            entry = pending.pop(target)
            approved[entry["user_id"]] = {"user_name": entry["user_name"], "approved_at": NOW}
        elif action == "revoke":
            approved.pop(target, None)
        (self.dir / f"{platform}-pending.json").write_text(json.dumps(pending), encoding="utf-8")
        (self.dir / f"{platform}-approved.json").write_text(json.dumps(approved), encoding="utf-8")
        return 0, "Approved"


class ManagerTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="signal-")
        self.addCleanup(self.tmp.cleanup)
        root = Path(self.tmp.name)
        self.profile_home = root / "hermes" / "profiles" / "staff"
        self.pairing = self.profile_home / "platforms" / "pairing"
        self.pairing.mkdir(parents=True)
        self.rpc, self.daemon = FakeRPC(), FakeDaemon()
        self.cli = FakeHermesCLI(self.pairing)
        self.store = ChatStore(root / "mercury" / "chats.sqlite3")
        self.applied = 0

        async def apply():
            self.applied += 1

        self.m = ms.SignalManager(ms.SignalDeps(
            state_path=root / "mercury" / "signal" / "state.json", profile_home=self.profile_home,
            daemon=self.daemon, rpc=self.rpc, store=self.store, hermes_cli=self.cli, apply=apply,
            email_allowed=lambda e: e.endswith("@example.org"), clock=lambda: NOW))
        self.admin = {"email": "admin@example.org", "admin": True}

    async def registered(self, pin="2468"):
        await self.m.register({"number": "(312) 555-0123"}, self.admin)
        return await self.m.verify({"code": "123-456", "pin": pin}, self.admin)

    def request(self, request_id="0123456789abcdef", user_id=PERSON, name="Pat Doe", age_s=300):
        pending = json.loads((self.pairing / "signal-pending.json").read_text()) if (
            self.pairing / "signal-pending.json").exists() else {}
        pending[request_id] = {"user_id": user_id, "user_name": name, "created_at": NOW - age_s,
                               "salt": "00", "hash": "ff"}
        (self.pairing / "signal-pending.json").write_text(json.dumps(pending), encoding="utf-8")

    async def test_registering_a_number(self):
        self.assertIsNone(self.m.account_settings())
        self.assertFalse(self.m.wanted())
        status = await self.m.register({"number": "(312) 555-0123", "voice": False,
                                        "captcha": "signalcaptcha://signal-hcaptcha.5fad97ac.registration.P1_abcdefghijklmnop"},
                                       self.admin)
        self.assertEqual(self.rpc.calls[0], ("register", {"account": NUMBER, "voice": False,
                                                          "captcha": "signal-hcaptcha.5fad97ac.registration.P1_abcdefghijklmnop"}))
        self.assertEqual(status["pending_registration"]["account"], NUMBER)
        self.assertTrue(self.m.wanted())  # the daemon must run again after a redeploy
        self.assertEqual(self.daemon.started, 1)
        with self.assertRaises(ms.SignalError):
            await self.m.verify({"code": "12"}, self.admin)
        status = await self.m.verify({"code": "123-456", "pin": "2468"}, self.admin)
        self.assertEqual([c[0] for c in self.rpc.calls[1:4]], ["verify", "setPin", "updateProfile"])
        self.assertEqual(self.rpc.calls[1][1], {"account": NUMBER, "verificationCode": "123456", "pin": "2468"})
        self.assertEqual(self.rpc.calls[2][1], {"account": NUMBER, "pin": "2468"})
        self.assertEqual(self.rpc.calls[3][1]["givenName"], "Mercury")
        self.assertEqual((status["account"], status["enabled"], status["pin_set"], status["registered_by"]),
                         (NUMBER, True, True, "admin@example.org"))
        self.assertIsNone(status["pending_registration"])
        self.assertEqual(status["notes"], [])
        self.assertEqual(self.applied, 1)  # the staff profile gets the settings, the gateway restarts
        self.assertEqual(self.m.account_settings(), {"SIGNAL_HTTP_URL": "http://127.0.0.1:8686",
                                                     "SIGNAL_ACCOUNT": NUMBER})
        state = json.loads(self.m.d.state_path.read_text())
        self.assertNotIn("2468", json.dumps(state))  # the PIN is never kept by Mercury
        await self.m.register({"number": NUMBER, "voice": True}, self.admin)
        self.assertEqual(self.rpc.calls[-1], ("register", {"account": NUMBER, "voice": True, "reregister": True}))

    async def test_turning_signal_off_and_on(self):
        with self.assertRaises(ms.SignalError):
            await self.m.set_enabled({"enabled": False})
        await self.registered()
        status = await self.m.set_enabled({"enabled": False})
        self.assertEqual((status["enabled"], self.m.account_settings(), self.applied), (False, None, 2))
        await self.m.set_enabled({"enabled": True})
        self.assertEqual(self.m.account_settings()["SIGNAL_ACCOUNT"], NUMBER)

    async def test_a_registration_problem_is_reported(self):
        self.rpc.fail["register"] = "Captcha required for verification, use --captcha CAPTCHA"
        with self.assertRaises(ms.SignalError) as ctx:
            await self.m.register({"number": NUMBER}, self.admin)
        self.assertIn("Captcha required", str(ctx.exception))
        self.assertIsNone(self.m.state().get("pending"))
        for bad in ("12345", "+0123", "call me"):
            with self.assertRaises(ms.SignalError):
                await self.m.register({"number": bad}, self.admin)
        with self.assertRaises(ms.SignalError):
            await self.m.register({"number": NUMBER, "captcha": "not a captcha!"}, self.admin)
        del self.rpc.fail["register"]
        await self.m.register({"number": NUMBER}, self.admin)
        self.rpc.fail["setPin"] = "PIN too short"
        status = await self.m.verify({"code": "123456", "pin": "1234"}, self.admin)
        self.assertEqual((status["account"], status["pin_set"]), (NUMBER, False))
        self.assertIn("the PIN wasn't set", status["notes"][0])

    async def test_approving_people_ties_them_to_an_email(self):
        await self.registered()
        self.request()
        self.request("fedcba9876543210", user_id="+17735550199", name="Old Request", age_s=4000)  # expired
        self.request("not-a-request-id", user_id="+17735550177")
        status = await self.m.status()
        self.assertEqual([(r["request_id"], r["user_name"], r["age_minutes"]) for r in status["requests"]],
                         [("0123456789abcdef", "Pat Doe", 5)])
        for email, message in (("pat", "work email"), ("pat@gmail.com", "isn't one Mercury lets in")):
            with self.assertRaises(ms.SignalError) as ctx:
                await self.m.approve({"request_id": "0123456789abcdef", "email": email}, self.admin)
            self.assertIn(message, str(ctx.exception))
        self.cli.rc = 1
        with self.assertRaises(ms.SignalError) as ctx:
            await self.m.approve({"request_id": "0123456789abcdef", "email": "pat@example.org"}, self.admin)
        self.assertEqual(ctx.exception.status, 502)
        self.assertEqual(self.store.contacts("signal"), {})
        self.cli.rc = 0
        status = await self.m.approve({"request_id": "0123456789abcdef", "email": "Pat@Example.org"}, self.admin)
        self.assertEqual(self.cli.calls[-1], ("-p", "staff", "pairing", "approve", "signal", "0123456789abcdef"))
        self.assertEqual(status["requests"], [])
        self.assertEqual([(p["user_id"], p["user_name"], p["email"], p["linked_by"]) for p in status["people"]],
                         [(PERSON, "Pat Doe", "pat@example.org", "admin@example.org")])
        # Their Signal turns are logged under the email (the plugin's lookup by sender).
        self.assertEqual(EmailLookup(self.store.path)("signal-session-1", PERSON), "pat@example.org")
        self.assertEqual(EmailLookup(self.store.path)("signal-session-2", "+17735550100"), "+17735550100")
        with self.assertRaises(ms.SignalError) as ctx:
            await self.m.approve({"request_id": "0123456789abcdef", "email": "pat@example.org"}, self.admin)
        self.assertEqual(ctx.exception.status, 404)
        status = await self.m.set_email({"user_id": PERSON, "email": "pat.doe@example.org"}, self.admin)
        self.assertEqual(status["people"][0]["email"], "pat.doe@example.org")
        status = await self.m.revoke({"user_id": PERSON})
        self.assertEqual(self.cli.calls[-1], ("-p", "staff", "pairing", "revoke", "signal", PERSON))
        self.assertEqual((status["people"], self.store.contacts("signal")), ([], {}))
        with self.assertRaises(ms.SignalError):
            await self.m.revoke({"user_id": PERSON})

    async def test_a_populated_legacy_pairing_folder_wins(self):
        legacy = self.profile_home / "pairing"
        legacy.mkdir()
        (legacy / "signal-approved.json").write_text(json.dumps({PERSON: {"user_name": "Pat", "approved_at": NOW}}),
                                                     encoding="utf-8")
        self.assertEqual([p["user_id"] for p in self.m.approved()], [PERSON])


class HelperTests(unittest.TestCase):
    def test_numbers_and_captchas(self):
        for raw in ("+1 312 555 0123", "(312) 555-0123", "13125550123", "312.555.0123"):
            self.assertEqual(ms.normalize_number(raw), NUMBER)
        self.assertEqual(ms.normalize_number("+44 20 7946 0958"), "+442079460958")
        self.assertEqual(ms.captcha_token(""), "")
        self.assertEqual(ms.captcha_token("signalcaptcha://abc.def_ghi-jkl.mnopqrstuvwxyz"), "abc.def_ghi-jkl.mnopqrstuvwxyz")

    def test_the_daemon_listens_on_loopback_only(self):
        daemon = ms.SignalDaemon(Path("/opt/signal-cli/bin/signal-cli"), Path("/data/.mercury/signal-cli"))
        self.assertEqual(daemon.command(), [str(Path("/opt/signal-cli/bin/signal-cli")), "--config",
                                            str(Path("/data/.mercury/signal-cli")), "daemon", "--http",
                                            "127.0.0.1:8686", "--ignore-stories", "--send-read-receipts"])
        self.assertEqual(daemon.url, "http://127.0.0.1:8686")
        self.assertFalse(ms.SignalDaemon(Path("/nowhere/signal-cli"), Path("/tmp/x")).available())


class RPCTests(unittest.IsolatedAsyncioTestCase):
    async def test_results_errors_and_an_absent_daemon(self):
        seen = []

        def handler(request: httpx.Request) -> httpx.Response:
            if request.url.path == "/api/v1/check":
                return httpx.Response(200)
            body = json.loads(request.content)
            seen.append(body)
            if body["method"] == "verify":
                return httpx.Response(200, json={"jsonrpc": "2.0", "id": body["id"],
                                                 "error": {"code": -1, "message": "Verify error: Invalid verification code"}})
            return httpx.Response(200, json={"jsonrpc": "2.0", "id": body["id"], "result": {"version": "0.14.11"}})

        client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
        self.addAsyncCleanup(client.aclose)
        rpc = ms.SignalRPC("http://127.0.0.1:8686/", lambda: client)
        self.assertTrue(await rpc.check())
        self.assertEqual(await rpc.call("version"), {"version": "0.14.11"})
        self.assertEqual((seen[0]["jsonrpc"], seen[0]["method"], seen[0]["params"]), ("2.0", "version", {}))
        with self.assertRaises(ms.SignalError) as ctx:
            await rpc.call("verify", {"account": NUMBER, "verificationCode": "1"})
        self.assertIn("Invalid verification code", str(ctx.exception))

        def down(request):
            raise httpx.ConnectError("refused")

        dead = httpx.AsyncClient(transport=httpx.MockTransport(down))
        self.addAsyncCleanup(dead.aclose)
        rpc = ms.SignalRPC("http://127.0.0.1:8686", lambda: dead)
        self.assertFalse(await rpc.check())
        with self.assertRaises(ms.SignalError) as ctx:
            await rpc.call("version")
        self.assertEqual(ctx.exception.status, 503)


class ApiTests(ManagerTests):
    def app(self):
        users = {"admin": self.admin, "staff": {"email": "staff@example.org", "admin": False}}
        api = ms.SignalAPI(self.m, lambda request: users.get(request.headers.get("x-user", "")))
        return httpx.AsyncClient(transport=httpx.ASGITransport(app=Starlette(routes=api.routes())),
                                 base_url="https://mercury.example")

    async def test_only_admins_manage_signal(self):
        admin, staff = {"x-user": "admin"}, {"x-user": "staff"}
        async with self.app() as c:
            self.assertEqual((await c.get("/signal/api/status")).status_code, 401)
            self.assertEqual((await c.get("/signal/api/status", headers=staff)).status_code, 403)
            self.assertEqual((await c.post("/signal/api/register", json={"number": NUMBER}, headers=staff)).status_code, 403)
            self.assertEqual((await c.post("/signal/api/register", content="number=1", headers=admin)).status_code, 415)
            r = await c.get("/signal/api/status", headers=admin)
            self.assertEqual((r.status_code, r.json()["account"], r.json()["daemon"]["installed"]), (200, "", True))
            r = await c.post("/signal/api/register", json={"number": "nope"}, headers=admin)
            self.assertEqual(r.status_code, 400)
            self.assertIn("country code", r.json()["error"])
            r = await c.post("/signal/api/register", json={"number": NUMBER}, headers=admin)
            self.assertEqual((r.status_code, r.json()["pending_registration"]["account"]), (200, NUMBER))
            r = await c.post("/signal/api/verify", json={"code": "123456"}, headers=admin)
            self.assertEqual((r.status_code, r.json()["account"], r.json()["daemon"]["version"]), (200, NUMBER, "0.14.11"))
            r = await c.post("/signal/api/approve", json={"request_id": "0123456789abcdef", "email": "a@example.org"},
                             headers=admin)
            self.assertEqual(r.status_code, 404)


if __name__ == "__main__":
    unittest.main()
