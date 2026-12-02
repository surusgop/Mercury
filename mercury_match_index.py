"""Keeps the voter match index fresh: <MATCH_INDEX_SCHEMA>.match_index_<state>.

The staff agent's list matching (match_to_voter_file, in the plugin's prelude)
joins against these tables: each state's voter file with names, addresses,
phones and emails already normalised (surus_tools.build_match_index). The old
Surus Intelligence chatbot rebuilt them every night at 08:00 UTC; Mercury now
does the same, so the old app can be retired:

  * once a day at MATCH_INDEX_REFRESH_HOUR_UTC (default 9, an hour after the
    old app's run), and on demand from the admin's "Rebuild now" on /ask;
  * the nightly run skips a state whose index was built in the last
    MATCH_INDEX_FRESH_HOURS (default 20), so while the old app still runs only
    one of the two builds each night. "Rebuild now" always builds;
  * the build runs on the chatbot's cluster in its own execution context,
    starting the cluster if it is off (a few minutes per state);
  * the last result for each state is saved under MERCURY_DIR, so the admin
    view survives a restart.

Nothing here queries Databricks just to show the status: that would start the
cluster. The status is what Mercury's own runs reported.
"""
from __future__ import annotations

import datetime
import json
import os
import re
import threading
import time
from pathlib import Path
from typing import Callable, Iterable, Optional

CONTEXT_ID = "__match-index-maintenance__"   # the old app's maintenance session id
STATES = ("illinois", "wisconsin", "michigan")
RESULT_LINE = re.compile(r"^(BUILT|SKIP|ERROR) ([a-z_]+): (.*)$")
OUTPUT_MAX = 4000


def iso(ts: Optional[float]) -> Optional[str]:
    if ts is None:
        return None
    return datetime.datetime.fromtimestamp(ts, datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def build_code(states: Iterable[str], *, force: bool, fresh_hours: float) -> str:
    """Code run on the cluster (after the prelude): one result line per state."""
    return (
        f"for _mi_state in {[str(s) for s in states]!r}:\n"
        "    try:\n"
        "        _mi_table = match_index_table(_mi_state)\n"
        f"        if {bool(force)!r}:\n"
        "            _mi_df, _mi_note = None, 'rebuild requested'\n"
        "        else:\n"
        f"            _mi_df, _mi_note = _load_match_index(_surus_spark(), _mi_table, {float(fresh_hours)!r})\n"
        "        if _mi_df is not None and _mi_note.startswith('built '):\n"
        "            print(f'SKIP {_mi_state}: {_mi_table} was {_mi_note}')\n"
        "        else:\n"
        "            build_match_index(_mi_state)\n"
        "            print(f'BUILT {_mi_state}: {_mi_table} ({_mi_note})')\n"
        "    except Exception as _mi_e:\n"
        "        print(f'ERROR {_mi_state}: {type(_mi_e).__name__}: {_mi_e}')\n"
    )


def parse_results(text: str) -> dict[str, dict]:
    """{state: {"outcome": built|skipped|error, "detail": ...}} from the result lines."""
    out = {}
    for line in (text or "").splitlines():
        m = RESULT_LINE.match(line.strip())
        if m:
            kind, state, detail = m.groups()
            out[state] = {"outcome": {"BUILT": "built", "SKIP": "skipped", "ERROR": "error"}[kind],
                          "detail": detail.strip()}
    return out


class MatchIndexMaintainer:
    def __init__(self, executor_factory: Callable[[], object], status_path: Path, *,
                 states: Iterable[str] = STATES, refresh_hour_utc: int = 9, fresh_hours: float = 20.0,
                 enabled: bool = True, timeout_s: float = 3600.0,
                 clock: Callable[[], float] = time.time, sleep: Callable[[float], None] = time.sleep):
        self.executor_factory = executor_factory
        self.status_path = Path(status_path)
        self.states = [s.strip().lower() for s in states if s and s.strip()]
        self.refresh_hour_utc = int(refresh_hour_utc) % 24
        self.fresh_hours = float(fresh_hours)
        self.enabled = enabled
        self.timeout_s = timeout_s
        self._clock = clock
        self._sleep = sleep
        self._lock = threading.Lock()
        self._running = False
        self._stop = False
        self._saved = self._load()

    # ── saved status ──────────────────────────────────────────────────────────
    def _load(self) -> dict:
        try:
            data = json.loads(self.status_path.read_text(encoding="utf-8"))
            return data if isinstance(data, dict) else {}
        except (OSError, ValueError):
            return {}

    def _save(self) -> None:
        self.status_path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.status_path.with_suffix(".tmp")
        tmp.write_text(json.dumps(self._saved, indent=2), encoding="utf-8")
        os.replace(tmp, self.status_path)

    # ── one run ───────────────────────────────────────────────────────────────
    def _claim(self) -> bool:
        with self._lock:
            if self._running:
                return False
            self._running = True
            return True

    def rebuild(self, *, force: bool = False, reason: str = "nightly") -> dict:
        """Run synchronously; returns the status. A second call while one runs returns at once."""
        if not self._claim():
            return self.status()
        return self._run(force, reason)

    def rebuild_in_background(self, *, force: bool = True, reason: str = "admin") -> bool:
        if not self._claim():
            return False
        threading.Thread(target=self._run, args=(force, reason), name="match-index-rebuild", daemon=True).start()
        return True

    def _run(self, force: bool, reason: str) -> dict:
        started = self._clock()
        self._saved.update(last_started=iso(started), last_reason=reason, last_forced=force)
        error, output, results = None, "", {}
        try:
            ex = self.executor_factory()
            if ex is None:
                error = "Databricks is not configured (DATABRICKS_HOST and a token or service principal)."
            else:
                try:
                    outcome = ex.run(CONTEXT_ID, build_code(self.states, force=force, fresh_hours=self.fresh_hours),
                                     timeout_s=self.timeout_s)
                finally:
                    close = getattr(getattr(ex, "client", None), "close", None)
                    if callable(close):
                        close()
                output = outcome.text or ""
                results = parse_results(output)
                if outcome.status != "ok":
                    error = outcome.error or f"the run ended: {outcome.status}"
                else:
                    missing = [s for s in self.states if s not in results]
                    failed = [f"{s}: {r['detail']}" for s, r in results.items() if r["outcome"] == "error"]
                    if failed:
                        error = "; ".join(failed)
                    elif missing:
                        error = f"no result for {', '.join(missing)}: {output.strip()[-300:] or 'no output'}"
        except Exception as exc:  # keep the scheduler alive whatever happens
            error = f"{type(exc).__name__}: {exc}"
        finally:
            finished = self._clock()
            per_state = dict(self._saved.get("states") or {})
            for state, result in results.items():
                per_state[state] = {**result, "at": iso(finished)}
            self._saved.update(last_finished=iso(finished), error=error, output=output[-OUTPUT_MAX:],
                               states=per_state, runs=int(self._saved.get("runs") or 0) + 1)
            try:
                self._save()
            except OSError as exc:
                print(f"[match-index] could not save the status: {exc}", flush=True)
            with self._lock:
                self._running = False
        summary = ", ".join(f"{s} {r['outcome']}" for s, r in results.items()) or "no result"
        print(f"[match-index] {reason} run finished: {summary}" + (f"; ERROR {error}" if error else ""), flush=True)
        return self.status()

    # ── nightly schedule ──────────────────────────────────────────────────────
    def next_refresh(self, now: Optional[float] = None) -> float:
        now = self._clock() if now is None else now
        dt = datetime.datetime.fromtimestamp(now, datetime.timezone.utc)
        target = dt.replace(hour=self.refresh_hour_utc, minute=0, second=0, microsecond=0)
        if target <= dt:
            target += datetime.timedelta(days=1)
        return target.timestamp()

    def start_scheduler(self) -> Optional[threading.Thread]:
        if not self.enabled or not self.states:
            return None
        thread = threading.Thread(target=self._loop, name="match-index-scheduler", daemon=True)
        thread.start()
        return thread

    def _loop(self) -> None:
        while not self._stop:
            wait = self.next_refresh() - self._clock()
            while wait > 0 and not self._stop:  # in slices, so stop() is honoured within a minute
                step = min(wait, 60.0)
                self._sleep(step)
                wait -= step
            if self._stop:
                return
            self.rebuild(force=False, reason="nightly")

    def stop(self) -> None:
        self._stop = True

    # ── reporting ─────────────────────────────────────────────────────────────
    def status(self) -> dict:
        saved = self._saved
        return {
            "states": [{"state": s, **((saved.get("states") or {}).get(s) or {"outcome": None})} for s in self.states],
            "running": self._running,
            "auto_refresh": self.enabled,
            "refresh_hour_utc": self.refresh_hour_utc,
            "fresh_hours": self.fresh_hours,
            "next_refresh": iso(self.next_refresh()) if self.enabled else None,
            "last_started": saved.get("last_started"),
            "last_finished": saved.get("last_finished"),
            "last_reason": saved.get("last_reason"),
            "error": saved.get("error"),
            "output": saved.get("output") or "",
        }


def settings(env: dict) -> dict:
    """The maintainer's settings from the environment (the old app's variable names)."""
    def num(key: str, default: float) -> float:
        try:
            return float(str(env.get(key, "")).strip() or default)
        except ValueError:
            return default
    states = [s.strip().lower() for s in str(env.get("MATCH_INDEX_STATES") or ",".join(STATES)).split(",")
              if s.strip()]
    return {"states": states, "refresh_hour_utc": int(num("MATCH_INDEX_REFRESH_HOUR_UTC", 9)),
            "fresh_hours": num("MATCH_INDEX_FRESH_HOURS", 20.0),
            "enabled": str(env.get("MATCH_INDEX_AUTO_REFRESH", "true")).strip().lower()
            not in ("false", "0", "no", "off")}
