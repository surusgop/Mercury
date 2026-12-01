"""Match public officials to voter-file records by name + geography + district.

The voter file has no party registration to lean on (Wisconsin doesn't register by
party) and no address for these officials, so matching is deliberately conservative:

  1. Pull the state's rows whose normalized surname AND first name agree with someone
     in the roster (Mercury: the join runs on the chatbot's cluster, so only candidates
     come back, not every voter sharing a surname).
  2. Require first-name agreement (exact, or first-token / initial).
  3. Disambiguate with, in order: county district from the office title, birth year
     from a structured source, city, and registration plausibility.
  4. If ambiguity survives, say so -- never pick the most convenient row.

Output confidence:
  unique          exactly one candidate after name filtering
  disambiguated   several candidates, one survived district/DOB/city checks
  ambiguous       several plausible candidates; no record is emitted
  no_match        nobody in the file matches
"""
import re

import cluster
import jurisdiction

TABLE = "universal.deltatables.vcs_gold"

# state_file_id (the state's voter id) and external_id (the L2 voter id) travel with
# every match so results can be joined back to the voter file.
FETCH_COLS = """v.state_file_id, v.external_id, v.first_name, v.last_name, v.middle_name, v.birthdate,
  v.registered_at, v.sex, v.`registered_address.city` AS city, v.`registered_address.zip` AS zip,
  v.`registered_address.county` AS county, v.`precinct.name` AS precinct, v.county_district,
  v.state_upper_district, v.state_lower_district, v.ward"""


def norm(s):
    return re.sub(r"[^A-Za-z]", "", (s or "")).upper()


def surname_key(s):
    return norm(s)


def district_from_position(position):
    """'Supervisor, 5th District' -> 5 ; '10th District / Chair' -> 10."""
    m = re.search(r"(\d{1,2})(?:st|nd|rd|th)?\s*district", position or "", re.I)
    if not m:
        return None
    return int(m.group(1))


def district_from_record(rec):
    """'MILWAUKEE CNTY SUP DIST 05' -> 5; other counties' 'DIST 3' / 'DISTRICT 12' forms too."""
    d = rec.get("county_district") or ""
    m = re.search(r"DIST(?:RICT)?\s*(\d{1,2})\b", d, re.I)
    return int(m.group(1)) if m else None


def candidate_sql(people):
    """One statement: the state's voters whose normalized surname and first name agree
    with someone on the roster. Keys are letters only (norm), so they are safe in SQL."""
    pairs = sorted({(surname_key(p.get("last")), norm(split_first(p.get("first"))[0]))
                    for p in people})
    pairs = [(l, f) for l, f in pairs if l and f]
    if not pairs:
        return None
    values = ", ".join(f"('{l}', '{f}')" for l, f in pairs)
    state = jurisdiction.state()
    return f"""WITH roster AS (SELECT * FROM VALUES {values} AS roster(lk, fk)),
voters AS (
  SELECT *, UPPER(REGEXP_REPLACE(last_name, '[^A-Za-z]', '')) AS lk_,
            UPPER(REGEXP_REPLACE(first_name, '[^A-Za-z]', '')) AS fk_
  FROM {TABLE} WHERE `registered_address.state` = '{state}')
SELECT DISTINCT {FETCH_COLS}
FROM voters v JOIN roster r ON v.lk_ = r.lk
 AND (v.fk_ = r.fk OR startswith(v.fk_, r.fk) OR startswith(r.fk, v.fk_))"""


def fetch_candidates(people):
    sql = candidate_sql(people)
    return cluster.query(sql) if sql else []


def index_rows(rows):
    idx = {}
    for r in rows:
        idx.setdefault(surname_key(r.get("last_name")), []).append(r)
    return idx


def split_first(first):
    """'Sheldon A.' -> ('Sheldon', 'A') so the middle initial can be used as a tiebreak."""
    parts = [p for p in re.split(r"\s+", (first or "").strip()) if p]
    if len(parts) >= 2 and len(parts[-1].rstrip(".")) == 1:
        return parts[0], parts[-1].rstrip(".").upper()
    return (first or "").strip(), None


def plausible_age(rec, min_year=1935, max_year=2008):
    """An official is unlikely to be a 1926 birth record or a 2010 one."""
    b = rec.get("birthdate")
    if not b:
        return True                      # no birthdate: don't exclude on this basis
    y = str(b)[:4]
    return y.isdigit() and min_year <= int(y) <= max_year


def _first_match(a, b):
    a, b = norm(a), norm(b)
    if not a or not b:
        return False
    return a == b or a.startswith(b) or b.startswith(a)


def match_person(first, last, position, index, dob_year=None, city=None):
    """Return {confidence, record, reason, candidates}."""
    given, middle_initial = split_first(first)
    cands = [r for r in index.get(surname_key(last), []) if _first_match(given, r.get("first_name"))]
    if not cands:
        return {"confidence": "no_match", "record": None,
                "reason": f"no surname+first-name match anywhere in the {jurisdiction.state_name()} file",
                "candidates": 0}

    before_age = len(cands)
    cands = [r for r in cands if plausible_age(r)]
    detail = {"candidates": len(cands)}

    if not cands:
        return {"confidence": "no_match", "record": None,
                "reason": f"{before_age} name match(es), all with implausible birth years", **detail}

    if len(cands) > 1 and middle_initial:
        by_mi = [r for r in cands
                 if (r.get("middle_name") or "").strip().upper().startswith(middle_initial)]
        if len(by_mi) == 1:
            return {"confidence": "disambiguated", "record": by_mi[0],
                    "reason": f"{len(cands)} name matches narrowed to 1 by middle initial "
                              f"{middle_initial}", **detail}
        if by_mi:
            cands = by_mi

    if len(cands) == 1:
        return {"confidence": "unique", "record": cands[0],
                "reason": "single statewide voter-file record matching name", **detail}

    reasons = []
    # 0) the roster is about one county -> prefer that county's residents
    county = (jurisdiction.county() or "").upper()
    in_county = [r for r in cands if county and county in (r.get("county") or "").upper()]
    if 0 < len(in_county) < len(cands):
        cands = in_county
        reasons.append(f"{jurisdiction.county()} County residence")

    # 1) district from the office
    want_district = district_from_position(position)
    if want_district is not None:
        by_district = [r for r in cands if district_from_record(r) == want_district]
        if len(by_district) == 1:
            return {"confidence": "disambiguated", "record": by_district[0],
                    "reason": f"{len(cands)} name matches narrowed to 1 by county district "
                              f"{want_district} (from office title)", **detail}
        if by_district:
            cands = by_district
            reasons.append(f"district {want_district}")

    # 2) birth year from a structured source
    if dob_year and len(cands) > 1:
        by_year = [r for r in cands
                   if r.get("birthdate") and str(r["birthdate"])[:4].isdigit()
                   and abs(int(str(r["birthdate"])[:4]) - int(dob_year)) <= 1]
        if len(by_year) == 1:
            return {"confidence": "disambiguated", "record": by_year[0],
                    "reason": f"narrowed to 1 by birth year {dob_year} against voter-file "
                              f"birthdate", **detail}
        if by_year:
            cands = by_year
            reasons.append(f"birth year {dob_year}")

    # 3) the city the list gives
    if city and len(cands) > 1:
        by_city = [r for r in cands if norm(r.get("city")) == norm(city)]
        if by_city and len(by_city) < len(cands):
            cands = by_city
            reasons.append(f"city {city}")

    if len(cands) == 1:
        return {"confidence": "disambiguated", "record": cands[0],
                "reason": "narrowed to 1 by " + ", ".join(reasons), **detail}

    return {"confidence": "ambiguous", "record": None,
            "reason": f"{len(cands)} plausible records after name"
                      + (f" and {'/'.join(reasons)}" if reasons else "")
                      + "; no defensible tiebreak", **detail}


def enrich(people, dob_years=None, rows=None):
    """people: list of dicts with first/last/position. Returns dict keyed by name."""
    rows = fetch_candidates(people) if rows is None else rows
    idx = index_rows(rows)
    out = {}
    for p in people:
        key = f"{p.get('first','')} {p.get('last','')}".strip()
        dob = (dob_years or {}).get(key)
        out[key] = match_person(p.get("first", ""), p.get("last", ""),
                                p.get("position", ""), idx, dob_year=dob, city=p.get("city"))
    out["_meta"] = {"voter_rows_pulled": len(rows)}
    return out