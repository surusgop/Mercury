"""The voter match index's nightly refresh (mercury_match_index.py), which the old
chatbot used to run. The cluster is faked: the code sent to it is executed here
against stand-ins for the prelude's helpers."""

from __future__ import annotations

import ast
import contextlib
import datetime
import io
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from types import SimpleNamespace

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import mercury_match_index as mi  # noqa: E402


def at(hour, minute=0, day=2):
    return datetime.datetime(2026, 12, day, hour, minute, tzinfo=datetime.timezone.utc).timestamp()


def run_on_fake_cluster(code, notes, fail=()):
    """Execute the maintenance code with the prelude's helpers faked; returns (output, built states)."""
    built = []

    def build_match_index(state):
        if state in fail:
            raise RuntimeError(f"table {state}.deltatables.vcs_gold not found")
        built.append(state)

    env = {"match_index_table": lambda s: f"universal.chatbot.match_index_{s}",
           "_surus_spark": lambda: "spark",
           "_load_match_index": lambda spark, table, hours: notes[table.rsplit("_", 1)[1]],
           "build_match_index": build_match_index}
    out = io.StringIO()
    with contextlib.redirect_stdout(out):
        exec(compile(code, "<maintenance>", "exec"), env)
    return out.getvalue(), built


class FakeExecutor:
    """Runs the code like the cluster would and reports it as an Outcome."""

    def __init__(self, notes=None, fail=(), status="ok", error=None, gate=None):
        self.notes = notes or {s: (None, "not found") for s in mi.STATES}
        self.fail, self.status, self.error, self.gate = fail, status, error, gate
        self.calls = []
        self.client = SimpleNamespace(closed=False)
        self.client.close = lambda: setattr(self.client, "closed", True)

    def run(self, chat_id, code, *, timeout_s):
        self.calls.append((chat_id, timeout_s))
        if self.gate:
            self.gate.wait(5)
        if self.status != "ok":
            return SimpleNamespace(status=self.status, text="", error=self.error)
        text, self.built = run_on_fake_cluster(code, self.notes, self.fail)
        return SimpleNamespace(status="ok", text=text, error=None)


class MaintenanceCodeTests(unittest.TestCase):
    """The code that runs on the cluster."""

    NOTES = {"illinois": ("df", "built 2026-12-02 08:20 UTC"),
             "wisconsin": ("df", "stale: built 2026-11-30 08:21 UTC, 49h ago"),
             "michigan": (None, "not found")}

    def test_the_nightly_run_skips_a_state_built_recently(self):
        code = mi.build_code(mi.STATES, force=False, fresh_hours=20)
        ast.parse(code)
        out, built = run_on_fake_cluster(code, self.NOTES)
        self.assertEqual(built, ["wisconsin", "michigan"])
        self.assertEqual(mi.parse_results(out), {
            "illinois": {"outcome": "skipped",
                         "detail": "universal.chatbot.match_index_illinois was built 2026-12-02 08:20 UTC"},
            "wisconsin": {"outcome": "built", "detail": "universal.chatbot.match_index_wisconsin "
                                                        "(stale: built 2026-11-30 08:21 UTC, 49h ago)"},
            "michigan": {"outcome": "built", "detail": "universal.chatbot.match_index_michigan (not found)"}})

    def test_rebuild_now_builds_every_state_and_one_failure_spares_the_others(self):
        out, built = run_on_fake_cluster(mi.build_code(mi.STATES, force=True, fresh_hours=20), self.NOTES,
                                         fail=("wisconsin",))
        self.assertEqual(built, ["illinois", "michigan"])
        results = mi.parse_results(out)
        self.assertEqual([results[s]["outcome"] for s in mi.STATES], ["built", "error", "built"])
        self.assertEqual(results["wisconsin"]["detail"], "RuntimeError: table wisconsin.deltatables.vcs_gold not found")
        self.assertIn("(rebuild requested)", results["illinois"]["detail"])


class MaintainerTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="match-index-")
        self.addCleanup(self.tmp.cleanup)
        self.path = Path(self.tmp.name) / "match-index" / "status.json"
        self.now = at(9)

    def maintainer(self, executor, **kw):
        return mi.MatchIndexMaintainer(lambda: executor, self.path, clock=lambda: self.now, **kw)

    def test_a_run_records_each_state_and_survives_a_restart(self):
        ex = FakeExecutor(notes={"illinois": ("df", "built 2026-12-02 08:20 UTC"),
                                 "wisconsin": (None, "not found"), "michigan": (None, "not found")})
        status = self.maintainer(ex).rebuild()
        self.assertEqual(ex.calls, [(mi.CONTEXT_ID, 3600.0)])
        self.assertTrue(ex.client.closed)
        self.assertIsNone(status["error"])
        self.assertEqual([(s["state"], s["outcome"]) for s in status["states"]],
                         [("illinois", "skipped"), ("wisconsin", "built"), ("michigan", "built")])
        self.assertEqual((status["last_finished"], status["last_reason"]), ("2026-12-02T09:00:00Z", "nightly"))
        again = self.maintainer(None).status()  # a restart: read back from disk
        self.assertEqual(again["states"], status["states"])
        self.assertEqual(again["states"][1]["at"], "2026-12-02T09:00:00Z")

    def test_failures_are_reported_not_raised(self):
        cases = [
            (None, "Databricks is not configured"),
            (FakeExecutor(status="timeout"), "the run ended: timeout"),
            (FakeExecutor(status="error", error="The Databricks cluster did not start"), "did not start"),
            (FakeExecutor(fail=("michigan",)), "michigan: RuntimeError: table michigan.deltatables.vcs_gold"),
        ]
        for ex, expected in cases:
            self.path.unlink(missing_ok=True)
            status = self.maintainer(ex).rebuild(force=True, reason="admin")
            self.assertIn(expected, status["error"] or "", ex)
            self.assertFalse(status["running"])
        status = self.maintainer(FakeExecutor()).rebuild()  # the next good run clears the error
        self.assertIsNone(status["error"])

    def test_one_run_at_a_time(self):
        gate = threading.Event()
        ex = FakeExecutor(gate=gate)
        m = self.maintainer(ex)
        self.assertTrue(m.rebuild_in_background())
        self.assertTrue(m.status()["running"])  # claimed before the thread starts
        self.assertFalse(m.rebuild_in_background())
        self.assertTrue(m.rebuild()["running"])  # returns at once, runs nothing
        gate.set()
        for _ in range(100):
            if not m.status()["running"]:
                break
            threading.Event().wait(0.05)
        self.assertEqual(len(ex.calls), 1)
        self.assertEqual(m.status()["last_reason"], "admin")

    def test_the_nightly_run_is_at_the_refresh_hour(self):
        m = self.maintainer(FakeExecutor(), refresh_hour_utc=9)
        self.assertEqual(m.next_refresh(at(8, 59)), at(9))
        self.assertEqual(m.next_refresh(at(9)), at(9, day=3))
        self.assertEqual(m.next_refresh(at(23, 30)), at(9, day=3))
        self.now = at(8, 30)
        self.assertEqual(m.status()["next_refresh"], "2026-12-02T09:00:00Z")
        self.assertIsNone(self.maintainer(FakeExecutor(), enabled=False).start_scheduler())

    def test_the_scheduler_sleeps_until_the_hour_then_runs(self):
        clock = {"now": at(8, 58)}
        ran = []

        def sleep(seconds):
            clock["now"] += seconds

        m = mi.MatchIndexMaintainer(lambda: FakeExecutor(), self.path, clock=lambda: clock["now"], sleep=sleep)

        def rebuild(force, reason):
            ran.append((clock["now"], force, reason))
            m.stop()
            return {}
        m.rebuild = rebuild
        m._loop()
        self.assertEqual(ran, [(at(9), False, "nightly")])

    def test_settings_use_the_old_apps_variables(self):
        self.assertEqual(mi.settings({}), {"states": ["illinois", "wisconsin", "michigan"], "refresh_hour_utc": 9,
                                           "fresh_hours": 20.0, "enabled": True})
        self.assertEqual(mi.settings({"MATCH_INDEX_STATES": "Illinois, wisconsin", "MATCH_INDEX_REFRESH_HOUR_UTC": "7",
                                      "MATCH_INDEX_FRESH_HOURS": "12", "MATCH_INDEX_AUTO_REFRESH": "false"}),
                         {"states": ["illinois", "wisconsin"], "refresh_hour_utc": 7, "fresh_hours": 12.0,
                          "enabled": False})


if __name__ == "__main__":
    unittest.main()
