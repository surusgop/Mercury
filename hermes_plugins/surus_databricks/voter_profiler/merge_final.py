"""Merge web screening + voter-file match into one deliverable CSV.

No API calls: everything here comes from the run's own files. (Mercury: functions
instead of the SEI-specific CLI; the place comes from jurisdiction, and every
matched row carries the voter's state file id and external (L2) id.)
"""
import csv
from collections import Counter

import jurisdiction
import screening

VOTER_FIELDS = ("birthdate", "city", "zip", "county", "county_district",
                "precinct", "registered_at")

FIELDS = ["last", "first", "position", "years_filed", "role_class",
          "match_confidence", "voter_state_file_id", "voter_external_id", "voter_previous_last_names",
          "voter_birthdate", "voter_city", "voter_zip",
          "voter_county", "voter_district", "voter_precinct", "voter_registered",
          "enrichment_status", "web_verdict",
          "partisan_score", "partisan_label", "partisan_confidence",
          "sources_reasoning", "gov_sources", "news_sources", "linkedin"]


def reasoning(row, match, nonpartisan):
    """Plain-language account of how this row's partisanship was decided."""
    bits = []

    conf = match.get("confidence")
    rec = match.get("record") or {}
    if conf in ("unique", "disambiguated"):
        ident = f"{rec.get('first_name')} {rec.get('last_name')}"
        extra = ", ".join(x for x in [
            f"b. {str(rec.get('birthdate'))[:4]}" if rec.get("birthdate") else "",
            rec.get("city") or "",
            rec.get("county_district") or "",
        ] if x)
        bits.append(f"Voter-file match: {conf} ({ident}{'; ' + extra if extra else ''}) — "
                    f"{match.get('reason','')}.")
    elif conf == "ambiguous":
        bits.append(f"Voter-file: NOT matched — {match.get('reason','')}. "
                    f"Identity rests on web sources only.")
    elif conf == "no_match":
        bits.append(f"Voter-file: no record found in {jurisdiction.state_name()}; web sources only.")
    else:
        bits.append("Voter-file: not checked.")

    if nonpartisan:
        bits.append("Ballotpedia lists this office as nonpartisan, so no party label "
                    "is published for it.")
    elif row.get("partisan_basis"):
        bits.append(f"Partisan evidence: {row['partisan_basis']}.")
    elif row.get("verdict") == "error":
        bits.append("Web enrichment did not complete (API error or quota), so no partisan "
                    "evidence was gathered.")
    else:
        bits.append("No anchored party label, endorsement, donation record, or "
                    "Ballotpedia tag was found.")

    if row.get("partisan_score") not in ("", None):
        bits.append(f"Score {float(row['partisan_score']):+.2f} "
                    f"({row['partisan_label']}), confidence {row['partisan_confidence']}.")
    else:
        bits.append("No score emitted — a blank means no evidence, not a midpoint.")

    bits.append(f"Excluded by design: {jurisdiction.voter_file_note()}.")
    return " ".join(bits)


def merge(people, screened, matches):
    """people: the roster rows (first/last/position/years); screened: screening rows keyed
    'First Last'; matches: voter matches keyed the same way. Returns the output rows."""
    out_rows = []
    for r in people:
        key = f"{r['first']} {r['last']}"
        s = screened.get(key, {})
        m = matches.get(key, {})
        rec = m.get("record") or {}
        np_office = s.get("nonpartisan_office") in ("yes", True)
        out_rows.append({
            "last": r["last"], "first": r["first"],
            "position": r.get("position", ""), "years_filed": r.get("years", ""),
            "role_class": s.get("role_class") or screening.classify_role(r.get("position", "")),
            "match_confidence": m.get("confidence", ""),
            "voter_state_file_id": rec.get("state_file_id", ""),
            "voter_external_id": rec.get("external_id", ""),
            "voter_previous_last_names": " | ".join(rec.get("previous_last_names") or []),
            "voter_birthdate": rec.get("birthdate", ""),
            "voter_city": rec.get("city", ""),
            "voter_zip": rec.get("zip", ""),
            "voter_county": rec.get("county", ""),
            "voter_district": rec.get("county_district", ""),
            "voter_precinct": rec.get("precinct", ""),
            "voter_registered": rec.get("registered_at", ""),
            "enrichment_status": ("not_screened_error" if s.get("verdict") == "error"
                                  else "screened" if s else "not_screened"),
            "web_verdict": s.get("verdict", ""),
            "partisan_score": s.get("partisan_score", ""),
            "partisan_label": s.get("partisan_label", ""),
            "partisan_confidence": s.get("partisan_confidence", ""),
            "sources_reasoning": reasoning(s, m, np_office),
            "gov_sources": s.get("gov_urls", ""),
            "news_sources": s.get("news_urls", ""),
            "linkedin": s.get("linkedin_urls", ""),
        })
    return out_rows


def write_csv(rows, path):
    with open(path, "w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=FIELDS)
        w.writeheader()
        w.writerows(rows)


def summary(rows):
    return {"match": dict(Counter(r["match_confidence"] for r in rows)),
            "enrichment": dict(Counter(r["enrichment_status"] for r in rows)),
            "partisan": dict(Counter(r["partisan_label"] for r in rows))}
