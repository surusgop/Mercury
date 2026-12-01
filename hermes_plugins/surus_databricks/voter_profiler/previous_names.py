"""Voters' earlier last names, from the archived L2 voter-file snapshots.

L2 keeps a voter's id (LALVOTERID, the voter file's external_id) when the voter's
name changes, so a snapshot that has the same id under another last name records the
earlier name: a fact from the licensed file, not a guess. The snapshots are the
archived L2 voter tables (<state catalog>.archive.l2_vc_bronze_<vintage>); the table
built here keeps one row per voter and earlier last name, compared with today's
voter file (universal.deltatables.vcs_gold).

Building it (rerun when a new snapshot lands):
  1. run discover_sql() and pass its rows to build_sql();
  2. run the statement build_sql() returns.
The profiler reads the table with lookup(); if the table is missing it says so and
carries on without earlier names.
"""
import os
import re

TABLE = os.environ.get("VOTER_PROFILER_PREVIOUS_NAMES_TABLE", "universal.deltatables.vcs_previous_names")
VOTERS = "universal.deltatables.vcs_gold"
STATES = {"illinois": "IL", "wisconsin": "WI", "michigan": "MI"}
SNAPSHOT_RE = re.compile(r"^l2_vc_bronze_\d{4}[a-z]?$")


def discover_sql():
    """The archived voter-file snapshots, one row each: catalog, schema, table, created."""
    catalogs = ", ".join(f"'{c}'" for c in STATES)
    return ("SELECT table_catalog, table_schema, table_name, CAST(created AS DATE) AS created "
            "FROM system.information_schema.tables "
            f"WHERE table_catalog IN ({catalogs}) AND table_schema = 'archive' "
            "AND table_name LIKE 'l2\\_vc\\_bronze\\_%' ORDER BY table_catalog, table_name")


def _ident(name):
    if not re.fullmatch(r"[A-Za-z0-9_]+", name or ""):
        raise ValueError(f"unexpected table name part: {name!r}")
    return name


def build_sql(snapshots, table=TABLE, voters=VOTERS):
    """CREATE OR REPLACE the earlier-names table from discover_sql()'s rows.

    A row is kept when the same L2 id has the same first name (letters only) and a
    birth year within a year in both files, so a reassigned or merged id doesn't
    produce a false "earlier name". change_kind separates real changes from spelling
    corrections (one letter, or two in a long name)."""
    parts = []
    for s in snapshots:
        catalog, schema, name = (_ident(s["table_catalog"]), _ident(s["table_schema"]), _ident(s["table_name"]))
        if catalog not in STATES or not SNAPSHOT_RE.match(name):
            continue
        created = re.sub(r"[^0-9-]", "", str(s.get("created") or ""))[:10] or "1900-01-01"
        parts.append(
            f"  SELECT '{STATES[catalog]}' AS state, '{name[len('l2_vc_bronze_'):]}' AS snapshot, "
            f"DATE'{created}' AS snapshot_date, LALVOTERID AS external_id, Voters_StateVoterID AS state_file_id, "
            f"Voters_FirstName AS first_name, Voters_LastName AS last_name, CAST(Voters_BirthDate AS STRING) AS birth "
            f"FROM {catalog}.{schema}.{name}")
    if not parts:
        raise ValueError("no archived voter-file snapshots to build from")
    union = "\n  UNION ALL\n".join(parts)
    return f"""CREATE OR REPLACE TABLE {table}
COMMENT 'Earlier last names of voters: the same L2 voter id under another last name in an archived L2 snapshot. Built by Mercury (voter_profiler/previous_names.py) from {len(parts)} snapshots.'
AS
WITH snaps AS (
{union}
),
norm AS (
  SELECT state, snapshot, snapshot_date, external_id, state_file_id, last_name,
         regexp_replace(upper(last_name), '[^A-Z]', '') AS last_key,
         regexp_replace(upper(first_name), '[^A-Z]', '') AS first_key,
         try_cast(regexp_extract(birth, '(19|20)[0-9][0-9]', 0) AS INT) AS birth_year
  FROM snaps
  WHERE external_id IS NOT NULL AND last_name IS NOT NULL AND trim(last_name) <> ''
),
seen AS (
  SELECT external_id, last_key,
         max_by(upper(trim(last_name)), snapshot_date) AS last_name,
         collect_set(first_key) AS first_keys,
         max(birth_year) AS birth_year,
         min(snapshot_date) AS first_seen, max(snapshot_date) AS last_seen,
         min_by(snapshot, snapshot_date) AS first_snapshot, max_by(snapshot, snapshot_date) AS last_snapshot
  FROM norm GROUP BY external_id, last_key
),
cur AS (
  SELECT external_id, state_file_id, `registered_address.state` AS state,
         upper(trim(first_name)) AS first_name, upper(trim(last_name)) AS last_name,
         regexp_replace(upper(first_name), '[^A-Z]', '') AS first_key,
         regexp_replace(upper(last_name), '[^A-Z]', '') AS last_key,
         try_cast(regexp_extract(CAST(birthdate AS STRING), '(19|20)[0-9][0-9]', 0) AS INT) AS birth_year
  FROM {voters}
  WHERE external_id IS NOT NULL
)
SELECT cur.external_id, cur.state_file_id, cur.state, cur.first_name,
       cur.last_name AS current_last_name, seen.last_name AS previous_last_name,
       seen.first_seen, seen.last_seen, seen.first_snapshot, seen.last_snapshot,
       CASE WHEN levenshtein(seen.last_key, cur.last_key) <= 1
                 OR (least(length(seen.last_key), length(cur.last_key)) >= 6
                     AND levenshtein(seen.last_key, cur.last_key) <= 2)
            THEN 'spelling' ELSE 'name change' END AS change_kind,
       current_timestamp() AS built_at
FROM seen JOIN cur ON seen.external_id = cur.external_id
WHERE seen.last_key <> cur.last_key
  AND array_contains(seen.first_keys, cur.first_key)
  AND (seen.birth_year IS NULL OR cur.birth_year IS NULL OR abs(seen.birth_year - cur.birth_year) <= 1)"""


def _quote(values):
    clean = [re.sub(r"[^A-Za-z0-9_-]", "", str(v)) for v in values if v]
    return ", ".join(f"'{v}'" for v in dict.fromkeys(clean) if v)


def lookup(external_ids, query=None, state_file_ids=()):
    """{voter id: [{"last_name", "first_seen", "last_seen"}, ...]}, newest first, for real
    name changes (spelling corrections left out). Keyed by the external id and the state
    file id of each row, so either id finds the voter. Only the same voter id counts: a
    different voter at the same address is never taken for a name change."""
    ext, sfid = _quote(external_ids), _quote(state_file_ids)
    if not (ext or sfid):
        return {}
    if query is None:
        import cluster
        query = cluster.query
    conds = ([f"external_id IN ({ext})"] if ext else []) + ([f"state_file_id IN ({sfid})"] if sfid else [])
    where = conds[0] if len(conds) == 1 else "(" + " OR ".join(conds) + ")"
    rows = query(f"SELECT external_id, state_file_id, previous_last_name, first_seen, last_seen FROM {TABLE} "
                 f"WHERE change_kind = 'name change' AND {where}")
    out = {}
    for r in sorted(rows, key=lambda r: str(r.get("last_seen") or ""), reverse=True):
        item = {"last_name": r["previous_last_name"], "first_seen": str(r.get("first_seen") or "")[:10],
                "last_seen": str(r.get("last_seen") or "")[:10]}
        for key in dict.fromkeys(k for k in (r.get("external_id"), r.get("state_file_id")) if k):
            out.setdefault(key, []).append(item)
    return out


def attach(people, query=None):
    """Put each voter's earlier last names on the person dict (previous_names and
    previous_last_names), by the voter's external id, or its state file id when that is
    the only id known. Names the upload already gave (source "upload") are kept after
    the voter file's. Returns how many people have one."""
    ext = [p.get("external_id") or p.get("voter_id") for p in people]
    sfid = [p.get("state_file_id") for p in people if not (p.get("external_id") or p.get("voter_id"))]
    found = lookup(ext, query, sfid)
    n = 0
    for p in people:
        names = list(found.get(p.get("external_id") or p.get("voter_id") or "")
                     or found.get(p.get("state_file_id") or "") or [])
        known = {str(x["last_name"]).upper() for x in names}
        for x in p.get("previous_names") or []:
            if x.get("source") == "upload" and str(x["last_name"]).upper() not in known:
                names.append(x)
                known.add(str(x["last_name"]).upper())
        p["previous_names"] = names
        p["previous_last_names"] = [x["last_name"] for x in names]
        n += bool(names)
    return n
