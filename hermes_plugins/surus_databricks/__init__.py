"""Surus Databricks plugin for Hermes (installed by Mercury into the staff and
optimizer profiles).

Tools
  execute_python    run Python/PySpark in this chat's session on the chatbot's
                    Databricks cluster (toolset `surus_databricks`)
  surus_procedure   load a long procedure document on demand (toolset
                    `surus_optimizer`, optimizer profile only)

Hooks log usage to the chatbot's Delta tables (see usage_log.py / chatlog.py).

Settings are the chatbot's own environment variables: DATABRICKS_HOST,
DATABRICKS_TOKEN or DATABRICKS_CLIENT_ID/SECRET, DATABRICKS_CLUSTER_ID,
SURUS_VOLUME, MATCH_INDEX_SCHEMA, LOG_TABLE_PREFIX, CHAT_LOGGING,
TOOL_TIMEOUT_SECONDS, TOOL_OUTPUT_MAX_CHARS, COMMAND_POLL_SECONDS,
CONTEXT_TIMEOUT_SECONDS.

Module imports stay light (stdlib + httpx) so Mercury itself can import the
helpers; Hermes-only modules are imported inside functions.
"""
from __future__ import annotations

import os
import threading
import time
from pathlib import Path
from typing import Optional

DEFAULT_CLUSTER_ID = "0323-203611-a2zxrlbg"        # the chatbot's all-purpose cluster
DEFAULT_VOLUME = "/Volumes/universal/chatbot/files"
DEFAULT_MATCH_INDEX_SCHEMA = "universal.chatbot"
DEFAULT_LOG_TABLE_PREFIX = "universal.logging.chatbot"
PROMPT_NAMES = {"staff": "default", "optimizer": "opti_bot"}  # the old chatbot's prompt names
PROCEDURES_DIR = Path(__file__).parent / "procedures"

EXECUTE_PYTHON_SCHEMA = {
    "name": "execute_python",
    "description": (
        "Run Python (PySpark) code on the Surus Databricks cluster in this chat's persistent session. "
        "Variables persist between calls, like a notebook; if the cluster restarted, recreate them. "
        "`spark` is the cluster SparkSession; pandas (pd) and numpy (np) are imported. Print what you "
        "need to see: output is returned as text (long output is shortened, so print summaries, "
        "counts and .limit()-ed samples rather than whole tables). A bare expression on the last line "
        "is displayed, e.g. `df.limit(10).toPandas()`. To give the user a file, call "
        "`export_csv(df, \"name.csv\")` with a pandas or Spark DataFrame. To show a chart or map, build a "
        "Plotly figure (px and go are imported; px.bar / px.line / px.scatter, px.choropleth or "
        "px.scatter_geo for maps) and assign it to `plotly_figure`; it is shown under your answer in the "
        "Surus colors, so don't style it. Load a file the user uploaded with `load_csv(path)` and match a "
        "people list to a state voter file with `match_to_voter_file(df, state=...)`."
    ),
    "parameters": {
        "type": "object",
        "properties": {"code": {"type": "string", "description": "Python code to run on the cluster."}},
        "required": ["code"],
    },
}

SURUS_PROCEDURE_SCHEMA = {
    "name": "surus_procedure",
    "description": (
        "Load a Surus procedure document. 'optimization_injection' is the full step-by-step procedure "
        "for annotating, analyzing, scoring or injecting optimization tracking cells into a Databricks "
        "notebook. Load it before doing any of those tasks and follow it exactly."
    ),
    "parameters": {
        "type": "object",
        "properties": {"name": {"type": "string", "enum": ["optimization_injection"]}},
        "required": ["name"],
    },
}

PEOPLE_RESEARCH_SCHEMA = {
    "name": "people_research_rules",
    "description": (
        "Load the voter profiler's people-research rules: sources, name-only screening, namesake guards, "
        "partisan scoring, and what never to output. Load and follow them before running the voter profiler "
        "or discussing its results."
    ),
    "parameters": {"type": "object", "properties": {}},
}

VOTER_PROFILER_RUN_SCHEMA = {
    "name": "voter_profiler_run",
    "description": (
        "Run the Surus voter profiler on a CSV the user uploaded to this chat, in the background. "
        "kind='screen': a roster of names (officials, board members, filers, candidates; columns first/last "
        "name or one name column, ideally position): web screening for identity, partisan leaning with its "
        "sources, and a voter-file match carrying each voter's state_file_id and external_id. "
        "kind='dossier': people to profile (an L2 export, a screening or match result, a CSV of "
        "state_file_id / external_id, or plain first and last names with a city): ids in the file are used "
        "as given, names are matched to the voter file, and each voter's full voter-file row is loaded. "
        "A full profile of every voter: voter-file fields, household, "
        "FEC donations, news, web and social media (Facebook, Instagram, X, TikTok, LinkedIn...). People-search "
        "sites and pages that don't name the voter are left out, and social media is grouped by platform "
        "(accounts, then posts that mention them). Each hit is tagged 'likely theirs' (their name and their "
        "city, county or ZIP) or 'same name' (may be a namesake). depth sets searches per voter: quick ~3, "
        "standard ~4, deep ~12 (every platform searched on its own), plus one each time a search with their "
        "city finds nothing about them and is run again without it. Earlier last names (a maiden name, say) come from archived copies of the voter file "
        "(same voter id, another last name); those voters are also searched under them, 2-3 searches more "
        "per earlier name, and screening matches list them. Rerunning the same file, kind, state and county resumes that job; "
        "only_verdicts=['ambiguous','no_signal','error'] re-attacks just those names. Tell the user the "
        "estimated cost this returns before or as it starts."
    ),
    "parameters": {
        "type": "object",
        "properties": {
            "kind": {"type": "string", "enum": ["screen", "dossier"]},
            "file": {"type": "string", "description": "Name of the uploaded CSV, e.g. 'filers.csv'."},
            "state": {"type": "string", "enum": ["IL", "WI", "MI"]},
            "county": {"type": "string", "description": "County the roster is about, e.g. 'Cook'. Omit for statewide."},
            "title": {"type": "string", "description": "Report title, e.g. 'Cook County board candidates'."},
            "depth": {"type": "string", "enum": ["quick", "standard", "deep"],
                      "description": "Dossiers: searches per voter (quick ~3, standard ~4, deep ~12). Default standard."},
            "extra_terms": {"type": "array", "items": {"type": "string"}, "maxItems": 5,
                            "description": "Dossiers: extra searches per voter, e.g. ['obituary', 'church']. One search each."},
            "deep_partisan": {"type": "boolean", "description": "Screening: two extra political searches per name."},
            "only_verdicts": {"type": "array", "items": {"type": "string",
                              "enum": ["confirmed_official", "likely", "ambiguous", "no_signal", "error"]}},
            "limit": {"type": "integer", "description": "Only the first N names (a pilot run)."},
            "budget": {"type": "integer", "description": "Stop after this many SerpApi searches (no cap by default)."},
            "fresh": {"type": "boolean", "description": "Start over instead of resuming the earlier run of this file."},
        },
        "required": ["kind", "file", "state"],
    },
}

VOTER_PROFILER_STATUS_SCHEMA = {
    "name": "voter_profiler_status",
    "description": "Progress and results of this chat's voter-profiler jobs (newest first), or of one job_id.",
    "parameters": {"type": "object", "properties": {"job_id": {"type": "string"}}},
}


def _int_env(name: str, default: int) -> int:
    try:
        return int(os.environ.get(name, "") or default)
    except ValueError:
        return default


def _float_env(name: str, default: float) -> float:
    try:
        return float(os.environ.get(name, "") or default)
    except ValueError:
        return default


def _interrupted() -> bool:
    try:
        from tools.interrupt import is_interrupted
    except Exception:
        return False
    return is_interrupted()


class _PluginState:
    """Per-profile singletons, built on first use so loading never needs Databricks."""

    def __init__(self, state_dir: Path):
        self.state_dir = state_dir
        self._executor = None
        self._lock = threading.Lock()
        self._cluster_seen = (0.0, False)

    def executor(self):
        with self._lock:
            if self._executor is None:
                from .dbx import DatabricksClient
                from .executor import ClusterExecutor
                client = DatabricksClient.from_env()
                if client is None:
                    return None
                self._executor = ClusterExecutor(
                    client, os.environ.get("DATABRICKS_CLUSTER_ID", "").strip() or DEFAULT_CLUSTER_ID,
                    os.environ.get("SURUS_VOLUME", "").strip() or DEFAULT_VOLUME,
                    self.state_dir / "contexts.json",
                    match_index_schema=os.environ.get("MATCH_INDEX_SCHEMA", "").strip() or DEFAULT_MATCH_INDEX_SCHEMA,
                    poll_s=_float_env("COMMAND_POLL_SECONDS", 1.0),
                    context_timeout_s=_float_env("CONTEXT_TIMEOUT_SECONDS", 1200.0),
                )
            return self._executor

    def cluster_running(self) -> bool:
        """Cached for 30 s so the log flusher does not poll the cluster API every cycle."""
        checked_at, running = self._cluster_seen
        if time.time() - checked_at < 30:
            return running
        ex = self.executor()
        running = bool(ex) and ex.client.cluster_state(ex.cluster_id) in ("RUNNING", "RESIZING")
        self._cluster_seen = (time.time(), running)
        return running

    def write_log(self, kind: str, command: str) -> bool:
        from .chatlog import LOG_CONTEXT_ID
        ex = self.executor()
        if ex is None:
            return False
        outcome = ex.run_raw(LOG_CONTEXT_ID, command)
        return outcome.status == "ok" and "SURUS_LOG_OK" in (outcome.text or "")


def databricks_configured() -> bool:
    from .dbx import DatabricksClient
    return DatabricksClient.from_env() is not None


def make_execute_python(state: _PluginState):
    def execute_python(args: dict, session_id: Optional[str] = None, task_id: Optional[str] = None, **_) -> str:
        from .dbx import DatabricksError
        from .executor import format_result, safe_chat_id
        code = str((args or {}).get("code") or "")
        if not code.strip():
            return "ERROR: no code was given."
        ex = state.executor()
        if ex is None:
            return "ERROR: Databricks is not configured for Mercury (DATABRICKS_HOST and a token are missing)."
        try:
            outcome = ex.run(safe_chat_id(session_id or task_id or ""), code,
                             timeout_s=_float_env("TOOL_TIMEOUT_SECONDS", 1800.0), interrupted=_interrupted)
        except DatabricksError as exc:
            return f"ERROR: Databricks request failed: {exc}"
        return format_result(outcome, _int_env("TOOL_OUTPUT_MAX_CHARS", 8000))
    return execute_python


def surus_procedure(args: dict, **_) -> str:
    name = str((args or {}).get("name") or "")
    path = PROCEDURES_DIR / f"{name}.md"
    if name != "optimization_injection" or not path.is_file():
        return "ERROR: unknown procedure. Available: optimization_injection."
    return path.read_text(encoding="utf-8")


VOTER_PROFILER_DIR = Path(__file__).parent / "voter_profiler"
_runner_module = None


def _voter_profiler_runner():
    """runner.py, loaded by path: the profiler's own modules have generic names
    (report, records, match...), so its folder never goes on Hermes' sys.path."""
    global _runner_module
    if _runner_module is None:
        import importlib.util
        spec = importlib.util.spec_from_file_location("surus_voter_profiler_runner", VOTER_PROFILER_DIR / "runner.py")
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        _runner_module = module
    return _runner_module


def voter_profiler_run(args: dict, session_id: Optional[str] = None, task_id: Optional[str] = None, **_) -> str:
    try:
        return _voter_profiler_runner().start(session_id or task_id or "", args or {})
    except Exception as exc:  # the agent gets the reason, not a crash
        return f"ERROR: could not start the voter profiler: {type(exc).__name__}: {exc}"


def voter_profiler_status(args: dict, session_id: Optional[str] = None, task_id: Optional[str] = None, **_) -> str:
    try:
        return _voter_profiler_runner().status(session_id or task_id or "", args or {})
    except Exception as exc:
        return f"ERROR: could not read the voter profiler's status: {type(exc).__name__}: {exc}"


def people_research_rules(args: dict, **_) -> str:
    return (VOTER_PROFILER_DIR / "people_research.md").read_text(encoding="utf-8")


def register(ctx) -> None:
    from hermes_constants import get_hermes_home
    from .chatlog import ChatLog
    from .usage_log import EmailLookup, UsageLogger

    profile = getattr(ctx, "profile_name", "") or "default"
    home = Path(get_hermes_home())
    state = _PluginState(home / "plugin-data" / "surus_databricks")

    ctx.register_tool(name="execute_python", toolset="surus_databricks", schema=EXECUTE_PYTHON_SCHEMA,
                      handler=make_execute_python(state), check_fn=databricks_configured)
    if profile == "optimizer":
        ctx.register_tool(name="surus_procedure", toolset="surus_optimizer", schema=SURUS_PROCEDURE_SCHEMA,
                          handler=surus_procedure)
    if profile == "staff":
        ctx.register_tool(name="voter_profiler_run", toolset="surus_profiler", schema=VOTER_PROFILER_RUN_SCHEMA,
                          handler=voter_profiler_run)
        ctx.register_tool(name="voter_profiler_status", toolset="surus_profiler",
                          schema=VOTER_PROFILER_STATUS_SCHEMA, handler=voter_profiler_status)
        ctx.register_tool(name="people_research_rules", toolset="surus_profiler", schema=PEOPLE_RESEARCH_SCHEMA,
                          handler=people_research_rules)

    mercury_dir = Path(os.environ.get("MERCURY_DIR") or home / "plugin-data" / "surus_databricks")
    logging_on = (os.environ.get("CHAT_LOGGING", "true").strip().lower() not in ("false", "0", "no", "off")
                  and databricks_configured())
    log = ChatLog(mercury_dir / "log-inbox" / profile,
                  os.environ.get("LOG_TABLE_PREFIX", "").strip() or DEFAULT_LOG_TABLE_PREFIX,
                  writer=state.write_log, cluster_running=state.cluster_running, enabled=logging_on)
    # A Mercury bot's scheduled runs have no chat owner: log them as "bot:<name>".
    is_bot = (mercury_dir / "bots" / profile / "bot.json").is_file()
    email_for = EmailLookup(mercury_dir / "chats.sqlite3", default=f"bot:{profile}" if is_bot else "unknown")
    UsageLogger(log, prompt_name=PROMPT_NAMES.get(profile, profile), email_for=email_for).register(ctx)
    if profile == "staff":  # Mercury's bots, for admins (the tools ask Mercury, which checks who it is)
        from .bots_tools import register_bot_tools
        register_bot_tools(ctx, email_for)
