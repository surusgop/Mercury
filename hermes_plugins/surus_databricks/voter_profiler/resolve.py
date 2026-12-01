"""Who each row of a dossier upload is, in the voter file.

An upload can be an L2 export, a screening or match result (the voter ids and the
voter_* columns a screening writes), a list of ids, or plain names. Every row is
resolved the same way:

  1. An id in the row (state_file_id, external_id / L2 Voter ID, or the voter_*
     columns) names the voter. It is kept as given and never re-matched by name.
  2. A row with no id is matched by name with the screening matcher (match.py).
     One voter, or one left after county, middle initial, birth year and city,
     is that voter; several with no tiebreak, or none, leaves the row unmatched.
  3. Every id loads the voter's full row from the voter file (vcs_gold), so the
     birthdate, city, county and address come from there, whatever the upload or
     the chat's match index lacks.

A voter is confirmed when a birth year is known (voter file or upload) and the two
agree. With no birth year anywhere the id is kept and the match marked unconfirmed:
a missing birthdate is not a non-match.
"""
import re
import time

import cluster
import jurisdiction
import match
import parsers

VOTERS = "universal.deltatables.vcs_gold"
VOTER_COLS = """state_file_id, external_id, first_name, middle_name, last_name, birthdate, sex, registered_at,
  `registered_address.address1` AS address1, `registered_address.city` AS city,
  `registered_address.state` AS state, `registered_address.zip` AS zip, `registered_address.county` AS county,
  `precinct.name` AS precinct, state_upper_district, state_lower_district"""

# Upload columns, by normalized header (lower case, runs of other characters -> "_").
COLUMNS = {
    "external_id": ("external_id", "voter_external_id", "l2_voter_id", "lalvoterid"),
    "state_file_id": ("state_file_id", "voter_state_file_id", "state_voter_id", "voters_statevoterid"),
    "either_id": ("voter_id",),  # L2 ids start with LAL; anything else is the state's id
    "first": ("first_name", "first", "given_name", "firstname", "voter_first_name"),
    "middle": ("middle_name", "middle", "voter_middle_name"),
    "last": ("last_name", "last", "surname", "lastname", "voter_last_name"),
    "name": ("name", "full_name", "fullname"),
    "city": ("voter_city", "residence_city", "city"),
    "county": ("voter_county", "county"),
    "zip": ("voter_zip", "residence_zip", "zip", "zip_code"),
    "state": ("voter_state", "state"),
    "birth": ("voter_birthdate", "voters_birthdate", "birthdate", "birth_date", "date_of_birth", "dob",
              "birth_year", "voter_birth_year"),
    "age": ("voters_age", "age"),
    "previous": ("voter_previous_last_names", "previous_last_names", "previous_last_name", "maiden_name"),
}


def _key(header):
    return re.sub(r"[^a-z0-9]+", "_", (header or "").strip().lower()).strip("_")


def _get(low, kind):
    for k in COLUMNS[kind]:
        if low.get(k):
            return low[k]
    return ""


def _year(value):
    m = re.search(r"(?:19|20)\d\d", str(value or ""))
    return int(m.group(0)) if m else None


def _quote(values):
    clean = [re.sub(r"[^A-Za-z0-9_-]", "", v or "") for v in values]
    return ", ".join(f"'{v}'" for v in dict.fromkeys(clean) if v)


def _split_name(full):
    full = (full or "").strip()
    if "," in full:
        last, first = [x.strip() for x in full.split(",", 1)]
        return first, last
    parts = full.split()
    return (" ".join(parts[:-1]), parts[-1]) if len(parts) >= 2 else ("", full)


def read_rows(path):
    """One entry per row: what the upload says about the person."""
    out = []
    for p in parsers.parse_file(path):
        low = {_key(k): (v or "").strip() for k, v in (p.get("raw") or {}).items() if k}
        ext, sfid = _get(low, "external_id"), _get(low, "state_file_id")
        either = _get(low, "either_id")
        if either and not (ext or sfid):
            ext, sfid = (either, "") if either.upper().startswith("LAL") else ("", either)
        first, last = _get(low, "first"), _get(low, "last")
        if not (first or last) and _get(low, "name"):
            first, last = _split_name(_get(low, "name"))
        if not (first or last or ext or sfid):
            continue
        age = _get(low, "age")
        born = _year(_get(low, "birth")) or (time.gmtime().tm_year - int(age) if age.isdigit() else None)
        previous = [x.strip() for x in re.split(r"[|;,/]", _get(low, "previous")) if x.strip()]
        out.append({"export": p, "external_id": ext, "state_file_id": sfid, "first": first,
                    "middle": _get(low, "middle"), "last": last, "city": _get(low, "city"),
                    "county": _get(low, "county"), "zip": _get(low, "zip"), "state": _get(low, "state"),
                    "birth_year": born, "previous": list(dict.fromkeys(previous))})
    return out


def person_from_voter(v):
    """A voter-file row in the shape parsers.normalize() gives an L2 export row."""
    age, born = "", ""
    b = str(v.get("birthdate") or "")
    if b[:4].isdigit():
        born, age = b[:4], str(time.gmtime().tm_year - int(b[:4]))
    first, last = v.get("first_name") or "", v.get("last_name") or ""
    return {"voter_id": v.get("external_id") or "", "state_file_id": v.get("state_file_id") or "",
            "external_id": v.get("external_id") or "", "first_name": first, "middle_name": v.get("middle_name") or "",
            "last_name": last, "full_name": " ".join(x for x in (first, last) if x),
            "address": v.get("address1") or "", "city": v.get("city") or "", "state": v.get("state") or "",
            "zip": v.get("zip") or "", "gender": v.get("sex") or "", "age": age, "birth_year": born,
            # No party registration in IL, WI or MI: a party column would be modeled; leave it out.
            "registered_party": "", "reg_date": str(v.get("registered_at") or ""), "county": v.get("county") or "",
            "precinct": v.get("precinct") or "", "household_parties": "", "raw": {}}


def _name_match(entries, warn):
    """Rows without an id: the screening matcher, by name (+ county, middle initial, birth year, city)."""
    todo = [e for e in entries if not (e["external_id"] or e["state_file_id"]) and e["first"] and e["last"]]
    if not todo:
        return
    roster = [{"first": f"{e['first']} {e['middle'][:1]}".strip(), "last": e["last"]} for e in todo]
    try:
        index = match.index_rows(match.fetch_candidates(roster))
    except Exception as exc:  # profiled by name and place only
        warn(f"names not matched to the voter file: {exc}")
        for e in todo:
            e["how"], e["reason"] = "not matched", f"the voter-file match failed ({exc})"
        return
    for e, r in zip(todo, roster):
        m = match.match_person(r["first"], r["last"], "", index, dob_year=e["birth_year"], city=e["city"])
        e["how"], e["reason"] = m["confidence"], m.get("reason") or ""
        if m.get("record"):
            e["external_id"] = m["record"].get("external_id") or ""
            e["state_file_id"] = m["record"].get("state_file_id") or ""
            e["matched_by_name"] = True


def _load_voters(entries, query, warn):
    ext = [e["external_id"] for e in entries if e["external_id"]]
    sfid = [e["state_file_id"] for e in entries if e["state_file_id"]]
    conds = []
    if sfid:
        conds.append(f"state_file_id IN ({_quote(sfid)})")
    if ext:
        conds.append(f"external_id IN ({_quote(ext)})")
    if not conds:
        return {}, {}
    try:
        rows = query(f"SELECT {VOTER_COLS} FROM {VOTERS} WHERE {' OR '.join(conds)}")
    except Exception as exc:  # keep the ids as given; the profile uses the upload's own fields
        warn(f"voter-file rows not loaded: {exc}")
        return {}, {}
    return ({r["external_id"]: r for r in rows if r.get("external_id")},
            {r["state_file_id"]: r for r in rows if r.get("state_file_id")})


def _blank_person():
    return {k: "" for k in ("voter_id", "state_file_id", "external_id", "first_name", "middle_name", "last_name",
                            "full_name", "address", "city", "state", "zip", "gender", "age", "birth_year",
                            "registered_party", "reg_date", "county", "precinct", "household_parties")}


def _person(e, gold):
    person = {**_blank_person(), **{k: v for k, v in e["export"].items() if v not in ("", None)}}
    for field, value in (("first_name", e["first"]), ("middle_name", e["middle"]), ("last_name", e["last"]),
                         ("city", e["city"]), ("county", e["county"]), ("zip", e["zip"]), ("state", e["state"])):
        if value and not person.get(field):
            person[field] = value
    if gold:  # the voter file is current; the upload fills only what it lacks
        person.update({k: v for k, v in person_from_voter(gold).items() if v not in ("", None, {})})
    person["external_id"] = e["external_id"] or (gold or {}).get("external_id") or ""
    person["state_file_id"] = e["state_file_id"] or (gold or {}).get("state_file_id") or ""
    person["voter_id"] = person["external_id"]
    person["state"] = person["state"] or jurisdiction.state()
    person["full_name"] = " ".join(x for x in (person["first_name"], person["last_name"]) if x) or person["full_name"]
    gold_year = _year((gold or {}).get("birthdate"))
    year = gold_year or e["birth_year"]
    person["birth_year"] = str(year or "")
    if year and not person.get("age"):
        person["age"] = str(time.gmtime().tm_year - year)
    person["previous_names"] = [{"last_name": x, "source": "upload"} for x in e["previous"]
                                if x.upper() != (person["last_name"] or "").upper()]
    person["previous_last_names"] = [x["last_name"] for x in person["previous_names"]]
    person["voter_match"] = _verdict(e, gold, person, gold_year)
    return person


def _verdict(e, gold, person, gold_year):
    """How this row was tied to a voter, and whether a birth year confirms it."""
    has_id = bool(person["external_id"] or person["state_file_id"])
    how = e.get("how") or ("id" if has_id else "not matched")
    if how == "id":
        which = "L2 voter id" if e["external_id"] else "state file id"
        detail = f"by the {which} in the upload" + ("" if gold else "; that id is not in the current voter file, "
                                                                 "so it is kept as given")
    elif e.get("matched_by_name"):
        detail = f"by name: {e['reason']}"
    elif how == "ambiguous":
        detail = f"not matched: {e['reason']}"
    else:
        detail = f"not matched: {e.get('reason') or 'no id in the upload and no first and last name to match'}"
    notes = []
    if gold and e["city"] and match.norm(e["city"]) != match.norm(gold.get("city")):
        notes.append(f"the upload says {e['city']}, the voter file says {gold.get('city')}")
    confirmed = False
    if has_id:
        if gold_year and e["birth_year"] and abs(gold_year - e["birth_year"]) > 1:
            notes.append(f"the upload's birth year {e['birth_year']} differs from the voter file's {gold_year}")
        elif gold_year or e["birth_year"]:
            confirmed = True
        else:
            notes.append("no birthdate in the voter file or the upload, so the match is unconfirmed; "
                         "the id is kept")
    return {"how": how, "confirmed": confirmed, "detail": "; ".join([detail, *notes])}


def _household(people, query, warn):
    """Everyone registered at the people's addresses, for household linkage."""
    keys = sorted({(p["address"], p["zip"]) for p in people if p.get("address") and p.get("zip")})
    known = {p.get("external_id") for p in people if p.get("external_id")}
    out = []
    for i in range(0, len(keys), 200):
        pairs = " OR ".join(f"(`registered_address.address1` = '{a.replace(chr(39), chr(39) * 2)}' AND "
                            f"`registered_address.zip` = '{re.sub(r'[^0-9-]', '', z)}')" for a, z in keys[i:i + 200])
        try:
            rows = query(f"SELECT {VOTER_COLS} FROM {VOTERS} WHERE {pairs}")
        except Exception as exc:  # the dossiers are still worth delivering
            warn(f"household members not looked up: {exc}")
            return out
        out += [person_from_voter(v) for v in rows if v.get("external_id") not in known]
    return out


def resolve(path, query=None, warn=print):
    """(people, all records for household linkage, counts) for a dossier upload."""
    query = query or cluster.query
    entries = read_rows(path)
    _name_match(entries, warn)
    by_ext, by_sfid = _load_voters(entries, query, warn)
    people, seen = [], set()
    for e in entries:
        gold = by_ext.get(e["external_id"]) or by_sfid.get(e["state_file_id"])
        person = _person(e, gold)
        if not (person["full_name"] or person["external_id"] or person["state_file_id"]):
            continue
        key = person["external_id"] or person["state_file_id"] or f"{person['full_name']}|{person['city']}".lower()
        if key not in seen:
            seen.add(key)
            people.append(person)
    counts = {"by_id": 0, "by_name": 0, "not_matched": 0, "unconfirmed": 0}
    for p in people:
        m = p["voter_match"]
        bucket = "by_id" if m["how"] == "id" else "by_name" if m["how"] in ("unique", "disambiguated") else "not_matched"
        counts[bucket] += 1
        counts["unconfirmed"] += bucket != "not_matched" and not m["confirmed"]
    return people, people + _household(people, query, warn), counts


def describe(counts):
    """'3 by id, 1 by name, 1 not matched (2 unconfirmed)' for the job's status line."""
    parts = [f"{counts['by_id']} matched by id", f"{counts['by_name']} by name"]
    if counts["not_matched"]:
        parts.append(f"{counts['not_matched']} not matched to the voter file")
    tail = f" ({counts['unconfirmed']} without a birth year to confirm)" if counts["unconfirmed"] else ""
    return "Voter file: " + ", ".join(parts) + tail
