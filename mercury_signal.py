"""Signal for Mercury: the staff assistant answers on a Signal number.

Mercury runs signal-cli (the official native build, in the image under /opt/signal-cli)
as a daemon on loopback next to the Hermes gateway:

    signal-cli --config <MERCURY_DIR>/signal-cli daemon --http 127.0.0.1:8686

Hermes' own Signal adapter, in the staff profile, reads messages from it (SSE on
/api/v1/events) and sends through it (JSON-RPC on /api/v1/rpc). The daemon has no
authentication, so it only ever listens on loopback. It runs in multi-account mode,
so the same JSON-RPC registers the number from the /signal page: `register` (by text
or call, sometimes with a captcha), `verify` with the code, then a Registration Lock
PIN (`setPin`) and the profile name (`updateProfile`).

Who may talk to it is Hermes' pairing: a stranger who messages the number gets a code
and a pending request. An admin approves the request on the /signal page and links
the number to the person's email; the usage logs read that link (contacts in
chats.sqlite3), so Signal turns are logged under the person, like web chats.
"""

from __future__ import annotations

import asyncio
import json
import os
import re
import time
from collections import deque
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Awaitable, Callable, Optional

import httpx
from starlette.requests import Request
from starlette.responses import JSONResponse, Response
from starlette.routing import Route

SIGNAL_HOST = "127.0.0.1"
SIGNAL_PORT = 8686
PROFILE = "staff"                  # the Hermes profile whose adapter answers on Signal
PLATFORM = "signal"
E164_RE = re.compile(r"^\+[1-9]\d{6,14}$")
REQUEST_ID_RE = re.compile(r"^[0-9a-fA-F]{16}$")
EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")
CODE_TTL_S = 3600                  # Hermes' pairing codes live an hour (gateway/pairing.py)
READY_TIMEOUT_S = 60.0
RESPAWN_DELAYS = (2, 5, 15, 30, 60)


class SignalError(Exception):
    """A request Mercury can't carry out, with the message to show and an HTTP status."""

    def __init__(self, message: str, status: int = 400):
        super().__init__(message)
        self.status = status


def normalize_number(value: Any) -> str:
    """+1 312 555 0123 / (312) 555-0123 style input → E.164 (+13125550123). US default."""
    raw = str(value or "").strip()
    digits = re.sub(r"\D", "", raw)
    if raw.startswith("+"):
        number = "+" + digits
    elif len(digits) == 10:
        number = "+1" + digits
    elif len(digits) == 11 and digits.startswith("1"):
        number = "+" + digits
    else:
        number = "+" + digits
    if not E164_RE.match(number):
        raise SignalError("Give the number with its country code, e.g. +1 312 555 0123.")
    return number


def captcha_token(value: Any) -> str:
    """The captcha from signalcaptchas.org: the whole signalcaptcha:// link, or its token."""
    text = str(value or "").strip()
    if not text:
        return ""
    if text.startswith("signalcaptcha://"):
        text = text[len("signalcaptcha://"):]
    if not re.fullmatch(r"[A-Za-z0-9._:\-]{20,4000}", text):
        raise SignalError("That doesn't look like a Signal captcha. Copy the link that starts with signalcaptcha://.")
    return text


# ── the signal-cli daemon ─────────────────────────────────────────────────────
class SignalDaemon:
    """Supervises `signal-cli daemon --http` on loopback: respawns it with backoff if it
    exits, and streams its output to the deploy log with a [signal-cli] prefix."""

    def __init__(self, binary: Path, data_dir: Path, *, host: str = SIGNAL_HOST, port: int = SIGNAL_PORT,
                 log: Callable[[str], None] = lambda line: print(line, flush=True)):
        self.binary = Path(binary)
        self.data_dir = Path(data_dir)
        self.host, self.port = host, port
        self.log = log
        self.lines: deque[str] = deque(maxlen=200)
        self.proc: Optional[asyncio.subprocess.Process] = None
        self.restarts = 0
        self.last_exit: Optional[int] = None
        self._task: Optional[asyncio.Task] = None
        self._stopping = False

    @property
    def url(self) -> str:
        return f"http://{self.host}:{self.port}"

    def available(self) -> bool:
        return self.binary.is_file() and os.access(self.binary, os.X_OK)

    def command(self) -> list[str]:
        return [str(self.binary), "--config", str(self.data_dir), "daemon", "--http", f"{self.host}:{self.port}",
                "--ignore-stories", "--send-read-receipts"]

    def running(self) -> bool:
        return self._task is not None and not self._task.done()

    async def start(self) -> bool:
        if self.running():
            return True
        if not self.available():
            self.log(f"[signal-cli] not installed at {self.binary}; Signal is unavailable")
            return False
        self.data_dir.mkdir(parents=True, exist_ok=True)
        try:
            os.chmod(self.data_dir, 0o700)  # the account's keys
        except OSError:
            pass
        self._stopping = False
        self._task = asyncio.create_task(self._supervise())
        return True

    async def _supervise(self) -> None:
        failures = 0
        while not self._stopping:
            started = time.monotonic()
            try:
                self.proc = await asyncio.create_subprocess_exec(
                    *self.command(), stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT)
            except OSError as exc:
                self.log(f"[signal-cli] could not start: {exc}")
                return
            self.log(f"[signal-cli] started pid={self.proc.pid} on {self.host}:{self.port}")
            assert self.proc.stdout
            async for raw in self.proc.stdout:
                line = raw.decode(errors="replace").rstrip()
                self.lines.append(line)
                self.log(f"[signal-cli] {line}")
            self.last_exit = await self.proc.wait()
            if self._stopping:
                return
            failures = 0 if time.monotonic() - started > 300 else failures + 1
            delay = RESPAWN_DELAYS[min(failures, len(RESPAWN_DELAYS) - 1)]
            self.restarts += 1
            self.log(f"[signal-cli] exited with code {self.last_exit}; restarting in {delay} s")
            await asyncio.sleep(delay)

    async def stop(self) -> None:
        self._stopping = True
        if self.proc and self.proc.returncode is None:
            self.proc.terminate()
            try:
                await asyncio.wait_for(self.proc.wait(), timeout=10)
            except asyncio.TimeoutError:
                self.proc.kill()
                await self.proc.wait()
        if self._task:
            self._task.cancel()
            await asyncio.gather(self._task, return_exceptions=True)
            self._task = None

    def status(self) -> dict:
        return {"installed": self.available(), "running": self.running() and bool(self.proc)
                and self.proc.returncode is None, "restarts": self.restarts, "last_exit": self.last_exit,
                "log": list(self.lines)[-15:]}


class SignalRPC:
    """JSON-RPC 2.0 to the daemon (POST /api/v1/rpc)."""

    def __init__(self, base_url: str, client: Callable[[], httpx.AsyncClient]):
        self.base_url = base_url.rstrip("/")
        self.client = client

    async def check(self) -> bool:
        try:
            r = await self.client().get(f"{self.base_url}/api/v1/check", timeout=3.0)
        except httpx.HTTPError:
            return False
        return r.status_code == 200

    async def call(self, method: str, params: Optional[dict] = None, *, timeout: float = 90.0) -> Any:
        payload = {"jsonrpc": "2.0", "id": f"mercury-{method}-{time.time_ns()}", "method": method,
                   "params": params or {}}
        try:
            r = await self.client().post(f"{self.base_url}/api/v1/rpc", json=payload, timeout=timeout)
        except httpx.HTTPError as exc:
            raise SignalError(f"signal-cli didn't answer ({type(exc).__name__}).", 503) from None
        try:
            data = r.json()
        except ValueError:
            raise SignalError(f"signal-cli answered HTTP {r.status_code}.", 502) from None
        if isinstance(data, dict) and data.get("error"):
            error = data["error"]
            message = error.get("message") if isinstance(error, dict) else str(error)
            raise SignalError(f"Signal: {message or 'request failed'}", 400)
        return data.get("result") if isinstance(data, dict) else None


# ── the manager ───────────────────────────────────────────────────────────────
@dataclass
class SignalDeps:
    state_path: Path                     # MERCURY_DIR/signal/state.json
    profile_home: Path                   # HERMES_HOME/profiles/staff (its pairing store)
    daemon: SignalDaemon
    rpc: SignalRPC
    store: Any                           # mercury_chat.ChatStore (contacts)
    hermes_cli: Callable[..., Awaitable[tuple[int, str]]]   # (*args) -> (exit code, output)
    apply: Callable[[], Awaitable[None]]  # re-write the staff profile's Signal settings, restart the gateway
    email_allowed: Callable[[str], bool]
    agent_ready: Callable[[], bool] = lambda: True   # the staff profile exists (Databricks configured)
    profile_name: str = "Mercury"
    about: str = "Surus Enterprises' AI assistant"
    clock: Callable[[], float] = time.time


class SignalManager:
    def __init__(self, deps: SignalDeps):
        self.d = deps
        self._lock = asyncio.Lock()

    # ── state ─────────────────────────────────────────────────────────────────
    def state(self) -> dict:
        try:
            data = json.loads(self.d.state_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return {}
        return data if isinstance(data, dict) else {}

    def _save(self, state: dict) -> None:
        self.d.state_path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.d.state_path.with_suffix(".tmp")
        tmp.write_text(json.dumps(state, indent=2) + "\n", encoding="utf-8")
        os.replace(tmp, self.d.state_path)

    def account(self) -> str:
        return str(self.state().get("account") or "")

    def account_settings(self) -> Optional[dict]:
        """What the staff profile's .env needs for Hermes' Signal adapter, or None when off."""
        state = self.state()
        if not state.get("account") or not state.get("enabled", True):
            return None
        return {"SIGNAL_HTTP_URL": self.d.daemon.url, "SIGNAL_ACCOUNT": state["account"]}

    def wanted(self) -> bool:
        """Run the daemon at boot: a number is registered or a registration is under way."""
        state = self.state()
        return bool(state.get("account") or state.get("pending"))

    async def ensure_daemon(self) -> None:
        if not self.d.daemon.available():
            raise SignalError("signal-cli isn't installed in this image.", 503)
        await self.d.daemon.start()
        deadline = time.monotonic() + READY_TIMEOUT_S
        while time.monotonic() < deadline:
            if await self.d.rpc.check():
                return
            await asyncio.sleep(1.0)
        raise SignalError("signal-cli didn't start within a minute; see the deploy log ([signal-cli] lines).", 503)

    # ── registration ──────────────────────────────────────────────────────────
    async def register(self, body: dict, user: dict) -> dict:
        number = normalize_number(body.get("number"))
        voice = bool(body.get("voice"))
        captcha = captcha_token(body.get("captcha"))
        async with self._lock:
            await self.ensure_daemon()
            params: dict = {"account": number, "voice": voice}
            if captcha:
                params["captcha"] = captcha
            if self.account() == number:
                params["reregister"] = True
            await self.d.rpc.call("register", params)
            state = self.state()
            state["pending"] = {"account": number, "voice": voice, "requested_at": self.d.clock(),
                                "requested_by": user.get("email") or ""}
            self._save(state)
        return await self.status()

    async def verify(self, body: dict, user: dict) -> dict:
        code = re.sub(r"[\s-]", "", str(body.get("code") or ""))
        if not re.fullmatch(r"\d{4,8}", code):
            raise SignalError("Type the code Signal sent (six digits).")
        pin = str(body.get("pin") or "").strip()
        if pin and not re.fullmatch(r"\S{4,64}", pin):
            raise SignalError("The PIN needs at least 4 characters and no spaces.")
        async with self._lock:
            state = self.state()
            pending = state.get("pending") or {}
            number = pending.get("account")
            if not number:
                raise SignalError("Send a code first.", 409)
            await self.ensure_daemon()
            params = {"account": number, "verificationCode": code}
            if pin:
                params["pin"] = pin  # only used if the number already has a Registration Lock
            await self.d.rpc.call("verify", params)
            notes = []
            if pin:
                try:
                    await self.d.rpc.call("setPin", {"account": number, "pin": pin})
                except SignalError as exc:
                    notes.append(f"The number is registered, but the PIN wasn't set: {exc}")
            try:
                await self.d.rpc.call("updateProfile", {"account": number, "givenName": self.d.profile_name,
                                                        "about": self.d.about})
            except SignalError as exc:
                notes.append(f"The profile name wasn't set: {exc}")
            state.update(account=number, enabled=True, registered_at=self.d.clock(),
                         registered_by=user.get("email") or "", pin_set=bool(pin) and not any("PIN" in n for n in notes))
            state.pop("pending", None)
            self._save(state)
        await self.d.apply()
        status = await self.status()
        status["notes"] = notes
        return status

    async def cancel(self) -> dict:
        state = self.state()
        state.pop("pending", None)
        self._save(state)
        return await self.status()

    async def set_enabled(self, body: dict) -> dict:
        if not self.account():
            raise SignalError("Register a number first.", 409)
        state = self.state()
        state["enabled"] = bool(body.get("enabled"))
        self._save(state)
        await self.d.apply()
        return await self.status()

    # ── people (Hermes pairing in the staff profile) ─────────────────────────
    def _pairing_dir(self) -> Path:
        """Hermes' get_hermes_dir("platforms/pairing", "pairing") for the staff profile:
        a populated legacy pairing/ wins, else platforms/pairing/."""
        legacy = self.d.profile_home / "pairing"
        try:
            if legacy.is_dir() and any(legacy.iterdir()):
                return legacy
        except OSError:
            return legacy
        return self.d.profile_home / "platforms" / "pairing"

    def _read(self, name: str) -> dict:
        try:
            data = json.loads((self._pairing_dir() / name).read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return {}
        return data if isinstance(data, dict) else {}

    def pending_requests(self) -> list[dict]:
        now = self.d.clock()
        out = []
        for request_id, info in self._read(f"{PLATFORM}-pending.json").items():
            created = info.get("created_at") if isinstance(info, dict) else None
            if not isinstance(created, (int, float)) or now - created > CODE_TTL_S or not REQUEST_ID_RE.match(request_id):
                continue
            out.append({"request_id": request_id, "user_id": info.get("user_id", ""),
                        "user_name": info.get("user_name", ""), "age_minutes": int((now - created) // 60)})
        return sorted(out, key=lambda r: r["age_minutes"])

    def approved(self) -> list[dict]:
        contacts = self.d.store.contacts(PLATFORM)
        out = []
        for user_id, info in self._read(f"{PLATFORM}-approved.json").items():
            info = info if isinstance(info, dict) else {}
            contact = contacts.get(user_id) or {}
            out.append({"user_id": user_id, "user_name": info.get("user_name", "") or contact.get("name", ""),
                        "approved_at": info.get("approved_at"), "email": contact.get("email", ""),
                        "linked_by": contact.get("linked_by", "")})
        return sorted(out, key=lambda r: r.get("approved_at") or 0, reverse=True)

    def _email(self, value: Any) -> str:
        email = str(value or "").strip().lower()
        if not EMAIL_RE.match(email):
            raise SignalError("Give the person's work email.")
        if not self.d.email_allowed(email):
            raise SignalError("That email isn't one Mercury lets in (Surus staff addresses only).")
        return email

    async def approve(self, body: dict, user: dict) -> dict:
        request_id = str(body.get("request_id") or "")
        email = self._email(body.get("email"))
        request = next((r for r in self.pending_requests() if r["request_id"] == request_id), None)
        if request is None:
            raise SignalError("That request is gone: it was approved already or it expired (after an hour).", 404)
        rc, out = await self.d.hermes_cli("-p", PROFILE, "pairing", "approve", PLATFORM, request_id)
        if rc != 0:
            raise SignalError(f"Hermes didn't approve it: {out.strip()[-300:] or f'exit code {rc}'}", 502)
        self.d.store.link_contact(PLATFORM, request["user_id"], email, name=request["user_name"],
                                  linked_by=user.get("email") or "")
        return await self.status()

    async def set_email(self, body: dict, user: dict) -> dict:
        user_id = str(body.get("user_id") or "")
        email = self._email(body.get("email"))
        person = next((p for p in self.approved() if p["user_id"] == user_id), None)
        if person is None:
            raise SignalError("That person isn't approved.", 404)
        self.d.store.link_contact(PLATFORM, user_id, email, name=person["user_name"], linked_by=user.get("email") or "")
        return await self.status()

    async def revoke(self, body: dict) -> dict:
        user_id = str(body.get("user_id") or "")
        if not any(p["user_id"] == user_id for p in self.approved()):
            raise SignalError("That person isn't approved.", 404)
        rc, out = await self.d.hermes_cli("-p", PROFILE, "pairing", "revoke", PLATFORM, user_id)
        if rc != 0:
            raise SignalError(f"Hermes didn't revoke it: {out.strip()[-300:] or f'exit code {rc}'}", 502)
        self.d.store.unlink_contact(PLATFORM, user_id)
        return await self.status()

    # ── messages from Mercury itself (e.g. Basecamp drafts for the admins) ────
    def admin_recipients(self, is_admin: Callable[[str], bool], only: Optional[str] = None) -> list[str]:
        """The Signal ids of approved people whose linked email is an admin's (only that one
        admin's, given `only`), while Signal is on."""
        if not self.account_settings():
            return []
        only = (only or "").strip().lower()
        return [p["user_id"] for p in self.approved() if p.get("email") and is_admin(p["email"])
                and (not only or p["email"].lower() == only)]

    async def send(self, recipients: list[str], text: str) -> None:
        if not recipients or not self.account_settings():
            return
        await self.d.rpc.call("send", {"account": self.account(), "recipient": list(recipients), "message": text})

    # ── the page's view ───────────────────────────────────────────────────────
    async def status(self) -> dict:
        state = self.state()
        daemon = self.d.daemon.status()
        version = None
        if daemon["running"] and await self.d.rpc.check():
            daemon["answering"] = True
            try:
                result = await self.d.rpc.call("version", timeout=10.0)
                version = result.get("version") if isinstance(result, dict) else result
            except SignalError:
                pass
        else:
            daemon["answering"] = False
        pending = state.get("pending")
        return {
            "daemon": {**daemon, "version": version},
            "agent_ready": self.d.agent_ready(),
            "account": state.get("account") or "",
            "enabled": bool(state.get("account")) and state.get("enabled", True),
            "registered_at": state.get("registered_at"),
            "registered_by": state.get("registered_by") or "",
            "pin_set": bool(state.get("pin_set")),
            "pending_registration": pending if isinstance(pending, dict) else None,
            "requests": self.pending_requests(),
            "people": self.approved(),
        }


# ── HTTP API (/signal/api/...) ────────────────────────────────────────────────
def _error(message: str, status: int) -> JSONResponse:
    return JSONResponse({"error": message}, status_code=status)


class SignalAPI:
    """Admin-only JSON API behind the /signal page."""

    def __init__(self, manager: SignalManager, identity: Callable[[Request], Optional[dict]]):
        self.m = manager
        self.identity = identity

    def routes(self) -> list[Route]:
        return [
            Route("/signal/api/status", self.status, methods=["GET"]),
            Route("/signal/api/register", self.post(lambda u, b: self.m.register(b, u)), methods=["POST"]),
            Route("/signal/api/verify", self.post(lambda u, b: self.m.verify(b, u)), methods=["POST"]),
            Route("/signal/api/cancel", self.post(lambda u, b: self.m.cancel()), methods=["POST"]),
            Route("/signal/api/enabled", self.post(lambda u, b: self.m.set_enabled(b)), methods=["POST"]),
            Route("/signal/api/approve", self.post(lambda u, b: self.m.approve(b, u)), methods=["POST"]),
            Route("/signal/api/email", self.post(lambda u, b: self.m.set_email(b, u)), methods=["POST"]),
            Route("/signal/api/revoke", self.post(lambda u, b: self.m.revoke(b)), methods=["POST"]),
        ]

    def _admin(self, request: Request) -> tuple[Optional[dict], Optional[Response]]:
        user = self.identity(request)
        if user is None:
            return None, _error("Sign in again.", 401)
        if not user.get("admin"):
            return None, _error("Only admins can manage Signal.", 403)
        return user, None

    async def status(self, request: Request) -> Response:
        _user, err = self._admin(request)
        if err:
            return err
        try:
            return JSONResponse(await self.m.status())
        except SignalError as exc:
            return _error(str(exc), exc.status)

    def post(self, work):
        async def handler(request: Request) -> Response:
            user, err = self._admin(request)
            if err:
                return err
            # JSON only: with SameSite=Lax cookies this keeps other sites from posting here.
            if "application/json" not in request.headers.get("content-type", ""):
                return _error("Send JSON.", 415)
            try:
                body = await request.json()
            except ValueError:
                return _error("Invalid JSON.", 400)
            if not isinstance(body, dict):
                return _error("Invalid JSON.", 400)
            try:
                return JSONResponse(await work(user, body))
            except SignalError as exc:
                return _error(str(exc), exc.status)
        return handler
