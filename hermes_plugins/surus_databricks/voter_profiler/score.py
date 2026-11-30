"""Combine signals into a partisanship score.

Score range: -1.0 (strong Democratic lean) .. +1.0 (strong Republican lean),
0 = unknown/centrist. Each signal carries a weight; the final score is the
weighted mean of the signals that are actually present, plus a confidence
estimate based on how many independent signals fired.

Signal weights (out of 10):
  party registration  6   (self-reported, but L2 'Parties Description' is often modeled)
  FEC donations       8   (revealed behavior with money)
  household parties   2   (weak, contextual)
"""

REGISTRATION_SCORE = {
    "democratic": -0.9, "democrat": -0.9,
    "republican": 0.9,
    "independent": 0.0, "no party": 0.0, "unaffiliated": 0.0,
    "libertarian": 0.4, "green": -0.7,
}


def _registration_signal(person):
    p = (person.get("registered_party") or "").lower().strip()
    for key, val in REGISTRATION_SCORE.items():
        if key in p:
            return val, 6, f"registered: {person['registered_party']}"
    return None, 0, None


def _fec_signal(fec):
    if not fec or fec.get("error") or not fec.get("records"):
        return None, 0, None
    dem, rep = fec["dem_total"], fec["rep_total"]
    if dem + rep == 0:
        return 0.0, 3, f"donated only to non-D/R committees (${fec['other_total']:.0f})"
    val = (rep - dem) / (rep + dem)
    n = len(fec["records"])
    weight = min(8, 5 + n)  # more donations -> more confidence
    return val, weight, f"${dem:.0f} to DEM cmtes / ${rep:.0f} to REP cmtes ({n} records)"


def _household_signal(person):
    h = (person.get("household_parties") or "").lower()
    if "democratic" in h and "republican" not in h:
        return -0.4, 2, f"household: {person['household_parties']}"
    if "republican" in h and "democratic" not in h:
        return 0.4, 2, f"household: {person['household_parties']}"
    return None, 0, None


def score_person(person, fec_data):
    signals = []
    for fn in (lambda: _registration_signal(person),
               lambda: _fec_signal(fec_data),
               lambda: _household_signal(person)):
        val, weight, note = fn()
        if val is not None:
            signals.append({"value": val, "weight": weight, "basis": note})

    if not signals:
        return {"score": None, "label": "unknown", "confidence": 0, "signals": []}

    total_w = sum(s["weight"] for s in signals)
    score = sum(s["value"] * s["weight"] for s in signals) / total_w
    confidence = min(1.0, total_w / 14)  # 14 ~= registration + several FEC records

    if score <= -0.35:
        label = "leans Democratic"
    elif score >= 0.35:
        label = "leans Republican"
    else:
        label = "mixed/centrist"

    return {"score": round(score, 2), "label": label,
            "confidence": round(confidence, 2), "signals": signals}
