"""FEC campaign-contribution lookup (free API, api.data.gov key).

Strongest public partisanship signal: individual contribution history.
Get a free key at https://api.data.gov/signup (DEMO_KEY works at low rate).
Set env FEC_API_KEY.
"""
import json
import os
import time
import urllib.error
import urllib.parse
import urllib.request

BASE = "https://api.open.fec.gov/v1"

# Map recipient committee party codes to a score direction
PARTY_SCORE = {"DEM": -1.0, "REP": 1.0}


def _get(path, params, retries=3):
    params = dict(params)
    params["api_key"] = os.environ.get("FEC_API_KEY", "DEMO_KEY")
    params["per_page"] = 100
    url = BASE + path + "?" + urllib.parse.urlencode(params)
    last = None
    for attempt in range(retries):
        try:
            req = urllib.request.Request(url, headers={"User-Agent": "voter-profiler/0.2"})
            with urllib.request.urlopen(req, timeout=45) as resp:
                return json.load(resp)
        except urllib.error.HTTPError as e:
            last = e
            if e.code in (429, 500, 502, 503, 504):
                time.sleep(4 * (attempt + 1))
                continue
            raise
        except Exception as e:
            last = e
            time.sleep(3 * (attempt + 1))
    raise last


def contributions(first, last, city=None, state=None, zip_code=None, variants=None):
    """Return {total, dem_total, rep_total, employers, occupations, records}.

    Tries every orthographic name variant (O'connor / Oconnor / middle initials /
    nicknames) and merges the hits, de-duplicating on (date, amount, committee).
    `variants` is a list of "Last, First" strings; defaults to the single exact name.
    """
    names = variants or [f"{last}, {first}"]
    dem = rep = other = 0.0
    employers, occupations = set(), set()
    records, seen, per_variant, errors = [], set(), {}, []

    for nm in names:
        params = {"contributor_name": nm, "sort": "-contribution_receipt_date"}
        if state:
            params["contributor_state"] = state
        if city:
            params["contributor_city"] = city.upper()
        try:
            data = _get("/schedules/schedule_a/", params)
        except Exception as e:
            per_variant[nm] = {"error": str(e)}
            errors.append(f"{nm}: {e}")
            continue

        hits = data.get("results", [])
        per_variant[nm] = len(hits)
        for item in hits:
            amt = item.get("contribution_receipt_amount") or 0
            committee = (item.get("committee") or {}).get("party") or ""
            cname = (item.get("committee") or {}).get("name", "")
            date = item.get("contribution_receipt_date")
            key = (date, amt, cname)
            if key in seen:
                continue
            seen.add(key)
            score = PARTY_SCORE.get(committee)
            if score is not None:
                if score < 0:
                    dem += amt
                else:
                    rep += amt
            else:
                other += amt
            if item.get("contributor_employer"):
                employers.add(item["contributor_employer"])
            if item.get("contributor_occupation"):
                occupations.add(item["contributor_occupation"])
            records.append({
                "date": date,
                "amount": amt,
                "committee": cname,
                "committee_party": committee,
                "cycle": item.get("two_year_transaction_period"),
                "matched_name_variant": nm,
                "contributor_name_as_filed": item.get("contributor_name"),
            })

    out = {
        "total": dem + rep + other,
        "dem_total": dem,
        "rep_total": rep,
        "other_total": other,
        "employers": sorted(employers),
        "occupations": sorted(occupations),
        "records": records,
        "variants_tried": names,
        "per_variant": per_variant,
    }
    # Only report an error if EVERY variant failed; a partial result is still a result.
    if errors and len(errors) == len(names):
        out["error"] = "; ".join(errors[:2])
    elif errors:
        out["partial_errors"] = errors[:3]
    return out
