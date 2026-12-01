"""Start and follow voter-profiler jobs from the staff agent's tools.

Runs inside Hermes (the plugin). A job is a directory under
MERCURY_DIR/voter-profiler/jobs/<id>/ and a background process (job.py) in its own
session, so it survives a Hermes restart; it does not survive a redeploy, and a
rerun of the same file picks up where it stopped (the ledger skips names done).

The job id is derived from the chat, the file, the kind and the place, so asking
again for the same thing resumes or re-attacks that job instead of paying twice.
"""
import hashlib
import json
import os
import sqlite3
import subprocess
import sys
import time
from contextlib import closing
from pathlib import Path

HERE = Path(__file__).resolve().parent
KINDS = ("screen", "dossier")
MAX_RUNNING = 3                 # across Mercury: the web APIs rate-limit by key and IP
STALE_S = 15 * 60               # a running job with no heartbeat this long has died
ENV_PASSTHROUGH = ("PATH", "HOME", "LANG", "LC_ALL", "TZ", "SSL_CERT_FILE", "REQUESTS_CA_BUNDLE",
                   "SERPAPI_KEY", "TAVILY_API_KEY", "FEC_API_KEY",
                   "DATABRICKS_HOST", "DATABRICKS_TOKEN", "DATABRICKS_CLIENT_ID", "DATABRICKS_CLIENT_SECRET",
                   "DATABRICKS_CLUSTER_ID", "SURUS_VOLUME")

_spawn = None  # tests install a fake: fn(job_dir) -> pid


def mercury_dir():
    return Path(os.environ.get("MERCURY_DIR") or Path.home() / ".mercury")


def home():
    return mercury_dir() / "voter-profiler"


def jobs_root():
    return home() / "jobs"


# ── the chat and its uploads (Mercury's chat records) ─────────────────────────
def chat_upload(session_id, name):
    """(chat_id, local path, uploads in the chat) for a file the user uploaded to this chat."""
    db = mercury_dir() / "chats.sqlite3"
    if not db.exists():
        return None, None, []
    with closing(sqlite3.connect(f"file:{db}?mode=ro", uri=True, timeout=5)) as conn:
        row = conn.execute("SELECT chat_id FROM chats WHERE session_id = ?", (session_id,)).fetchone()
        if not row:
            return None, None, []
        chat_id = row[0]
        try:
            uploads = conn.execute("SELECT name, local_path FROM uploads WHERE chat_id = ? ORDER BY created_at",
                                   (chat_id,)).fetchall()
        except sqlite3.Error:
            uploads = []
    path = next((p for n, p in uploads if n == name), None)
    return chat_id, (Path(path) if path else None), [n for n, _ in uploads]


def safe_folder(session_id):
    import re
    return re.sub(r"[^A-Za-z0-9_.-]", "_", session_id or "no-session")[:120] or "no-session"


# ── jobs ──────────────────────────────────────────────────────────────────────
def job_id_for(chat_id, kind, file, state, county):
    raw = "|".join([chat_id, kind, file, (state or "").upper(), (county or "").lower()])
    return f"{kind}-{hashlib.sha1(raw.encode('utf-8')).hexdigest()[:12]}"


def read_status(job_dir):
    try:
        status = json.loads((Path(job_dir) / "status.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    if status.get("state") == "running" and time.time() - float(status.get("heartbeat") or 0) > STALE_S:
        status["state"] = "interrupted"
    return status


def read_spec(job_dir):
    try:
        return json.loads((Path(job_dir) / "job.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def chat_jobs(chat_id):
    """This chat's jobs, newest first: [(job_dir, spec, status)]."""
    out = []
    root = jobs_root()
    if root.is_dir():
        for d in root.iterdir():
            spec = read_spec(d)
            if spec.get("chat_id") == chat_id:
                out.append((d, spec, read_status(d)))
    return sorted(out, key=lambda j: float(j[1].get("requested_at") or 0), reverse=True)


def running_count():
    root = jobs_root()
    if not root.is_dir():
        return 0
    return sum(1 for d in root.iterdir() if read_status(d).get("state") in ("queued", "running"))


def _import_path():
    """The gateway's own import path, for the job process.

    Hermes' launcher starts a bare interpreter (sys.executable) and adds its packages
    (httpx and the rest) to sys.path inside the gateway process at boot. A job started
    on that interpreter sees none of them unless it is handed the same path, and the
    Databricks client the job uses for the voter file and the delivery needs httpx."""
    seen, entries = set(), []
    for entry in sys.path:
        if entry and os.path.isabs(entry) and entry not in seen:
            seen.add(entry)
            entries.append(entry)
    return os.pathsep.join(entries)


def _env():
    env = {k: os.environ[k] for k in ENV_PASSTHROUGH if os.environ.get(k)}
    env.update(PYTHONPATH=_import_path(), VOTER_PROFILER_CACHE=str(home() / "cache"),
               VOTER_PROFILER_HOME=str(home()), PYTHONIOENCODING="utf-8", PYTHONUNBUFFERED="1")
    return env


def spawn(job_dir):
    if _spawn is not None:
        return _spawn(job_dir)
    log = open(Path(job_dir) / "job.log", "ab")
    kwargs = {"start_new_session": True} if os.name == "posix" else {}
    proc = subprocess.Popen([sys.executable, str(HERE / "job.py"), str(job_dir)], cwd=str(job_dir),
                            env=_env(), stdout=log, stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL, **kwargs)
    return proc.pid


def _by_path(name):
    """One of the profiler's modules, loaded by path, like runner.py itself: its generic
    module names (match, parsers...) never join the gateway's sys.path."""
    import importlib.util
    spec = importlib.util.spec_from_file_location(f"surus_voter_profiler_{name}", HERE / f"{name}.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def estimate(kind, path, options):
    """(people, rough SerpApi searches, rough Tavily calls) for the agent to tell the user."""
    jobmod = _by_path("job")
    if kind == "screen":
        n = len(jobmod.load_roster(path))
        if options.get("limit"):
            n = min(n, int(options["limit"]))
        tavily_calls = n * ((1 if options.get("tavily") else 0) + (1 if options.get("ballotpedia") else 0)
                            + (2 if options.get("partisan_deep") else 0))
        return n, round(n * 1.2), tavily_calls
    try:  # one per row (an L2 export in the vertical layout is one voter over many lines)
        n = sum(1 for _ in _by_path("parsers").parse_file(path))
    except Exception:
        n = 0
    if not n:  # a list of voter ids: one per row
        with open(path, encoding="utf-8-sig", errors="replace") as f:
            n = max(0, sum(1 for line in f if line.strip()) - 1)
    if options.get("limit"):
        n = min(n, int(options["limit"]))
    each = _by_path("queryplan").per_person_cost(options.get("depth") or "standard", options.get("extra_terms"))
    return n, n * each, 0


def start(session_id, args):
    kind = str(args.get("kind") or "screen")
    if kind not in KINDS:
        return "ERROR: kind must be 'screen' (a roster of names) or 'dossier' (voter records)."
    file = str(args.get("file") or "").strip()
    state = str(args.get("state") or "").strip().upper()
    county = str(args.get("county") or "").strip()
    if state not in ("IL", "WI", "MI"):
        return "ERROR: state must be IL, WI or MI (the states in the voter file)."
    chat_id, path, uploads = chat_upload(session_id, file)
    if chat_id is None:
        return "ERROR: this chat has no record in Mercury, so its uploads can't be found."
    if path is None or not path.exists():
        listed = ", ".join(uploads) or "none"
        return f"ERROR: no uploaded file named {file!r} in this chat. Uploaded files: {listed}."
    if not os.environ.get("SERPAPI_KEY"):
        return "ERROR: the voter profiler needs SERPAPI_KEY set in Mercury's Railway variables."
    options = {
        "tavily": bool(os.environ.get("TAVILY_API_KEY")), "ballotpedia": bool(os.environ.get("TAVILY_API_KEY")),
        "fec": bool(os.environ.get("FEC_API_KEY")), "partisan_deep": bool(args.get("deep_partisan")),
        "only_verdicts": [str(v) for v in (args.get("only_verdicts") or [])],
        "limit": int(args["limit"]) if args.get("limit") else None,
        "budget": int(args["budget"]) if args.get("budget") else None,
        "extra_terms": [str(t) for t in (args.get("extra_terms") or [])][:5],
        "depth": args.get("depth") if args.get("depth") in ("quick", "standard", "deep") else "standard",
    }
    job_id = job_id_for(chat_id, kind, file, state, county)
    job_dir = jobs_root() / job_id
    status = read_status(job_dir)
    if status.get("state") in ("queued", "running"):
        return describe(job_id, read_spec(job_dir), status, prefix="This job is already running.")
    if running_count() >= MAX_RUNNING:
        return f"ERROR: {MAX_RUNNING} voter-profiler jobs are already running in Mercury; try again when one finishes."
    if args.get("fresh") and job_dir.exists():
        import shutil
        shutil.rmtree(job_dir / "out", ignore_errors=True)
    job_dir.mkdir(parents=True, exist_ok=True)
    spec = {"id": job_id, "kind": kind, "chat_id": chat_id, "session_id": session_id,
            "chat_folder": safe_folder(session_id), "input": str(path), "input_name": file,
            "state": state, "county": county or None, "title": str(args.get("title") or "")[:80] or None,
            "options": options, "requested_at": time.time()}
    (job_dir / "job.json").write_text(json.dumps(spec, indent=2), encoding="utf-8")
    (job_dir / "status.json").write_text(json.dumps({"state": "queued", "message": "Starting",
                                                     "heartbeat": time.time()}), encoding="utf-8")
    people, searches, tavily_calls = estimate(kind, str(path), options)
    resumed = (job_dir / "out").exists() and any((job_dir / "out").iterdir())
    pid = spawn(job_dir)
    lines = [f"Started voter-profiler job {job_id} ({kind}) on {file}: {people} "
             f"{'names' if kind == 'screen' else 'records'}, {county + ' County, ' if county else ''}{state}."]
    if resumed:
        lines.append("It resumes the earlier run of this file: people already done are not looked up again.")
    lines.append(f"Rough cost: up to ~{searches} SerpApi searches"
                 + (f" and ~{tavily_calls} Tavily calls" if tavily_calls else "")
                 + " (cached lookups are free).")
    if kind == "screen" and not options["tavily"]:
        lines.append("TAVILY_API_KEY is not set, so pages are not read in full and Ballotpedia is skipped: "
                     "fewer names will be confirmed and fewer will get a partisan signal.")
    if not options["fec"]:
        lines.append("FEC_API_KEY is not set, so donation history is not used.")
    if kind == "dossier":
        lines.append(f"Each voter gets the full profile at {options['depth']} depth: voter file and household, "
                     "FEC, news, web and social media. People-search sites and pages that don't name the voter "
                     "are left out; social media is grouped by platform. Hits are tagged 'likely theirs' (their "
                     "name and their city, county or ZIP) or 'same name' (could be a namesake). A web or social "
                     "search that finds nothing about them with their city is run once more without it (one more "
                     "search each time). A voter with an earlier last name in the archived voter files (a maiden "
                     "name, say) is also searched under it: "
                     f"{_by_path('queryplan').previous_name_cost(options['depth'])} more searches per earlier name.")
    pace = "roughly 3 seconds per name" if kind == "screen" else "roughly 10 to 30 seconds per voter"
    lines.append(f"It runs in the background ({pace}). Check progress with voter_profiler_status; "
                 "the results appear under 'Files from this chat' when it finishes.")
    return "\n".join(lines) + f" (pid {pid})"


def describe(job_id, spec, status, prefix=""):
    state = status.get("state") or "unknown"
    lines = [prefix] if prefix else []
    total, done = status.get("total"), status.get("done")
    progress = f"{done}/{total}" if total else ""
    lines.append(f"Job {job_id} ({spec.get('kind')}, {spec.get('input_name')}): {state}"
                 + (f", {status.get('phase')}" if status.get("phase") and state == "running" else "")
                 + (f", {progress} done" if progress else "") + ".")
    if status.get("searches") is not None:
        lines.append(f"SerpApi searches so far: {status.get('searches')} (cache hits: {status.get('cache_hits', 0)}).")
    if status.get("message"):
        lines.append(f"Latest: {status['message']}")
    if state == "done":
        lines.append("Results (in the chat's files): " + ", ".join(status.get("outputs") or []))
        if status.get("result"):
            lines.append("Summary: " + json.dumps(status["result"], default=str))
    if state == "failed":
        lines.append(f"Error: {status.get('error')}")
    if state == "interrupted":
        lines.append("The job stopped (Mercury was probably redeployed). Run voter_profiler_run again with the "
                     "same file, kind, state and county to resume where it stopped.")
    return "\n".join(lines)


def status(session_id, args):
    chat_id, _, _ = chat_upload(session_id, "")
    if chat_id is None:
        return "No voter-profiler jobs in this chat."
    jobs = chat_jobs(chat_id)
    wanted = str((args or {}).get("job_id") or "").strip()
    if wanted:
        jobs = [j for j in jobs if j[1].get("id") == wanted]
    if not jobs:
        return "No voter-profiler jobs in this chat." if not wanted else f"No job {wanted} in this chat."
    return "\n\n".join(describe(spec.get("id"), spec, st) for _, spec, st in jobs[:5])
