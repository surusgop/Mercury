"""Parse L2-style voter file exports into a normalized person dict.

Handles two layouts:
  * vertical  (field,value per line -- L2's single-voter export)
  * wide      (header row, one voter per line)
"""
import csv


def _clean(v):
    return (v or "").strip()


def normalize(record: dict) -> dict:
    r = {k.strip(): _clean(v) for k, v in record.items() if k}
    return {
        "voter_id": r.get("L2 Voter ID") or r.get("voter_id", ""),
        "first_name": r.get("First Name", ""),
        "middle_name": r.get("Middle Name", ""),
        "last_name": r.get("Last Name", ""),
        "full_name": " ".join(x for x in [r.get("First Name", ""), r.get("Last Name", "")] if x),
        "address": r.get("Residence Address Line", ""),
        "city": r.get("Residence City", ""),
        "state": r.get("State", ""),
        "zip": r.get("Zip", ""),
        "gender": r.get("Voters Gender", ""),
        "age": r.get("Voters Age", ""),
        "registered_party": r.get("Parties Description", ""),
        "reg_date": r.get("Voters OfficialRegDate", ""),
        "ethnicity": r.get("Individual Ethnic Categories", ""),
        "turnout_generals": r.get("% Performance In Even Year Generals", ""),
        "turnout_primaries": r.get("% Performance In Even Year Primaries", ""),
        "congressional_district": r.get("Congressional District", ""),
        "state_senate_district": r.get("State Senate District", ""),
        "state_house_district": r.get("State House District", ""),
        "county": r.get("County", ""),
        "precinct": r.get("Precinct", ""),
        "household_parties": r.get("Residence Household Parties Description", ""),
        "raw": r,
    }


def parse_file(path: str):
    """Yield normalized person dicts from an L2 CSV export."""
    with open(path, newline="", encoding="utf-8-sig", errors="replace") as f:
        rows = list(csv.reader(f))

    # Detect vertical layout: a run of rows whose FIRST column is blank and whose
    # SECOND column holds a field name. (Checking only col 1 misreads a wide file,
    # whose header also has "First Name" there.)
    vertical_keys = {"L2 Voter ID", "First Name", "Last Name", "Parties Description",
                     "Residence Address Line", "Residence City"}
    key_hits = sum(1 for r in rows[:15]
                   if len(r) >= 2 and not (r[0] or "").strip()
                   and r[1].strip() in vertical_keys)
    if key_hits >= 3:
        record = {}
        for row in rows:
            if len(row) >= 3 and row[1]:
                record[row[1]] = row[2]
        yield normalize(record)
        return

    # Wide layout
    header = [h.strip() for h in rows[0]]
    for row in rows[1:]:
        if not any(row):
            continue
        record = dict(zip(header, row))
        yield normalize(record)
