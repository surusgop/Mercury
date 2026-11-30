"""Voter-file queries on the chatbot's all-purpose cluster.

The original pipeline used a Databricks SQL warehouse. Mercury runs the same SQL
on the chatbot's cluster instead (same cluster, same identity, one place to watch
costs), through the plugin's ClusterExecutor in a context of its own. Results
are written to a JSON file in the chatbot Volume and downloaded with the Files
API, because command output is truncated long before a big result fits.
"""
import importlib
import json
import os
import sys
import uuid
from pathlib import Path

_PLUGIN_DIR = Path(__file__).resolve().parents[1]      # .../surus_databricks
CONTEXT_KEY = "__voter_profiler__"
MAX_ROWS = 500_000

_executor = None
_query_override = None   # tests install a fake: fn(sql) -> rows


def _plugin():
    """The Surus Databricks plugin package this module ships inside."""
    parent = str(_PLUGIN_DIR.parent)
    if parent not in sys.path:
        sys.path.insert(0, parent)
    return importlib.import_module(_PLUGIN_DIR.name)


def executor():
    global _executor
    if _executor is None:
        plugin = _plugin()
        dbx = importlib.import_module(f"{_PLUGIN_DIR.name}.dbx")
        ex = importlib.import_module(f"{_PLUGIN_DIR.name}.executor")
        client = dbx.DatabricksClient.from_env()
        if client is None:
            raise RuntimeError("Databricks is not configured (DATABRICKS_HOST and a token)")
        state = Path(os.environ.get("VOTER_PROFILER_HOME") or ".") / "contexts.json"
        _executor = ex.ClusterExecutor(
            client, os.environ.get("DATABRICKS_CLUSTER_ID", "").strip() or plugin.DEFAULT_CLUSTER_ID,
            volume_root(), state)
    return _executor


def volume_root():
    plugin = _plugin()
    return (os.environ.get("SURUS_VOLUME", "").strip() or plugin.DEFAULT_VOLUME).rstrip("/")


def _command(sql, path):
    return "\n".join([
        "import json as _vpj, os as _vpo",
        f"_vp_rows = [r.asDict() for r in spark.sql({sql!r}).limit({MAX_ROWS}).collect()]",
        f"_vpo.makedirs(_vpo.path.dirname({path!r}), exist_ok=True)",
        f"with open({path!r}, 'w') as _vpf:",
        "    _vpj.dump(_vp_rows, _vpf, default=str)",
        "print('VP_ROWS', len(_vp_rows))",
    ])


def query(sql, timeout_s=1800):
    """Rows (list of dicts) for one Spark SQL statement."""
    if _query_override is not None:
        return _query_override(sql)
    ex = executor()
    path = f"{volume_root()}/voter_profiler/tmp/{uuid.uuid4().hex}.json"
    outcome = ex.run_raw(CONTEXT_KEY, _command(sql, path), timeout_s=timeout_s)
    if outcome.status != "ok" or "VP_ROWS" not in (outcome.text or ""):
        raise RuntimeError(f"voter-file query failed: {(outcome.error or outcome.text or outcome.status)[:500]}")
    try:
        return json.loads(ex.client.download(path).decode("utf-8"))
    finally:
        try:
            ex.client.delete(path)
        except Exception:
            pass
