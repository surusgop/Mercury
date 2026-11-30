"""Partisan-leaning estimation for local officials from text evidence.

Local offices (county board, commissions) are usually nonpartisan on the ballot,
so leaning has to be INFERRED from what people write. Signals, strongest first:

  explicit label      "X, a Democrat", "Democratic Supervisor X", "X (D)"
  endorsement         "endorsed by the Democratic Party of Wisconsin"
  donation history    FEC individual contributions (money, not words)
  organization        union / advocacy-org affiliation
  rhetoric            "progressive", "conservative" used about the person

Every pattern is ANCHORED to the person's name. Loose "party word in the same
sentence" matching misattributes claims from the other candidate in a race
("Chisholm is running as a Democrat against ... Cullen") and is not used.

Every signal keeps the sentence it came from, so a human can audit the score.
Output stays None when there is nothing — a fabricated 0.0 is worse than a blank.
"""
import re

PARTY = r"(?:Democrat(?:ic)?|Republican|GOP)"
PARTY_VAL = {"democrat": -1.0, "democratic": -1.0, "gop": 1.0, "republican": 1.0}

LEFT_ORGS = ("afl-cio", "afscme", "seiu", "wisconsin working families", "citizen action",
             "sierra club", "planned parenthood", "human rights campaign", "league of conservation",
             "naacp", "moms demand action", "for our future", "grassroots north shore")
RIGHT_ORGS = ("americans for prosperity", "maciver", "wisconsin institute for law",
              "right to life", "wisconsin manufacturers", "american majority",
              "heritage action", "club for growth", "nra")

COUNTER_WORDS = ("defeated", "challenged", "opponent", "opposed", "against", "unlike",
                 "rather than", "criticized", "blasted", "slammed", "attacked",
                 "beat", "lost to", "campaign against")

SENT_SPLIT = re.compile(r"(?<=[.!?])\s+|\n+")


def _sentences(text):
    return [s.strip() for s in SENT_SPLIT.split(text or "") if s.strip()]


def _mentions(sentence, first, last):
    s = sentence.lower()
    return last.lower() in s and (not first or first.lower()[:4] in s or first.lower()[:1] in s)


def _cue(sentence):
    low = sentence.lower()
    for w in COUNTER_WORDS:
        if w in low:
            return 0.5        # the party word probably describes someone else
    return 1.0


def _val_of(token):
    t = token.lower().strip()
    return PARTY_VAL.get(t, PARTY_VAL.get(t.rstrip("s"), 0.0))


def _name_re(first, last):
    """Tolerant name regex: 'Last, First', 'First Last', middle initials, trailing s'."""
    l = re.escape(last)
    f = re.escape(first.split()[0]) if first else r"[A-Z][a-z]+"
    return rf"(?:{f}\s+(?:[A-Z]\.\s*)?{l}|{l}\s*,?\s*{f})"


def explicit_label(text, first, last):
    """Party label ANCHORED to the name.

    Patterns accepted (each requires the name and the party word to be adjacent
    in one of these constructions, so a rival candidate's label can't leak in):
      Name (Democratic) | Name (D)          <- Ballotpedia style
      Name, a Democrat / Name is a Democrat
      Democratic Supervisor Name / Republican Sheriff Name
      Name is running as a Democrat
    """
    out = []
    nm = _name_re(first, last)

    patterns = [
        (rf"{nm}\s*\(\s*({PARTY}|Dem|Rep)\b", 6, "label"),
        (rf"{nm}\s*,\s*(?:a|an|the)?\s*({PARTY})\b", 6, "label"),
        (rf"\b({PARTY})\w*\s+(?:County\s+)?(?:Supervisor|Sheriff|Clerk|Treasurer|"
         rf"Executive|Candidate|Board\s+Member|Register\s+of\s+Deeds)\s+{nm}\b", 6, "label"),
        (rf"{nm}[^.]{{0,40}}\b(?:is|was|running\s+as)\b[^.]{{0,20}}\b(?:a|an)\s+({PARTY})\b", 5, "label"),
    ]
    for pat, weight, kind in patterns:
        for m in re.finditer(pat, text or "", re.I):
            val = _val_of(m.group(1))
            if val:
                out.append({"value": val, "weight": weight,
                            "basis": f"{kind}: {m.group(0)[:150]}"})
    return out


def parenthetical_tag(text, last):
    """'Smith (D-Wis.)' address-style tags."""
    out = []
    for m in re.finditer(rf"{re.escape(last)}\s*\(\s*(D|R)(?:\s*[-–]\s*[A-Za-z.]+)?\s*\)", text or ""):
        val = -1.0 if m.group(1).upper() == "D" else 1.0
        out.append({"value": val, "weight": 5, "basis": f"tag: {m.group(0)[:60]}"})
    return out


def endorsement(text, first, last):
    """Endorsement language where the person is the one being endorsed."""
    out = []
    nm = _name_re(first, last)
    patterns = [
        rf"{nm}[^.]{{0,80}}\b(?:endorsed|backed)\b[^.]{{0,60}}\b({PARTY})",
        rf"\b({PARTY})\w*[^.]{{0,40}}\b(?:endorses?|backs?|endorsed|backed)\b[^.]{{0,40}}{nm}",
        rf"{nm}\s+(?:has|was|is)\s+(?:been\s+)?(?:endorsed|backed)\s+by[^.]{{0,60}}({PARTY})",
    ]
    for pat in patterns:
        for m in re.finditer(pat, text or "", re.I):
            val = _val_of(m.group(1))
            if val:
                out.append({"value": val, "weight": 5,
                            "basis": f"endorsement: {m.group(0)[:150]}"})
    return out


def organizations(text, first, last):
    out = []
    for s in _sentences(text):
        if not _mentions(s, first, last):
            continue
        low = s.lower()
        for org in LEFT_ORGS:
            if org in low:
                out.append({"value": -0.6, "weight": 2, "basis": f"org: {org} — {s[:120]}"})
                break
        for org in RIGHT_ORGS:
            if org in low:
                out.append({"value": 0.6, "weight": 2, "basis": f"org: {org} — {s[:120]}"})
                break
    return out


def rhetoric(text, first, last):
    out = []
    for s in _sentences(text):
        if not _mentions(s, first, last):
            continue
        low = s.lower()
        if re.search(r"\bprogressive|liberal\b", low):
            out.append({"value": -0.5, "weight": 2, "basis": f"rhetoric: {s[:140]}"})
        elif re.search(r"\bconservative\b", low):
            out.append({"value": 0.5, "weight": 2, "basis": f"rhetoric: {s[:140]}"})
    return out


def fec_signal(fec_data):
    """Money is the least ambiguous signal when it exists."""
    if not fec_data or fec_data.get("error") or not fec_data.get("records"):
        return []
    dem, rep = fec_data.get("dem_total", 0), fec_data.get("rep_total", 0)
    if dem + rep == 0:
        return []
    val = (rep - dem) / (rep + dem)
    n = len(fec_data["records"])
    return [{"value": val, "weight": min(8, 5 + n),
             "basis": f"FEC: ${dem:,.0f} to DEM / ${rep:,.0f} to REP across {n} contributions"}]


def wikidata_signal(qid_facts):
    party = " ".join(qid_facts.get("member_of_political_party", [])).lower()
    if "democrat" in party:
        return [{"value": -0.9, "weight": 6, "basis": f"Wikidata party: {party}"}]
    if "republican" in party:
        return [{"value": 0.9, "weight": 6, "basis": f"Wikidata party: {party}"}]
    return []


def score(texts, first, last, fec_data=None, wikidata_facts=None, extra_signals=None):
    """Combine every available signal. `texts` is a list of page/snippet strings."""
    signals = []
    blob = "\n".join(t for t in texts if t)
    signals += explicit_label(blob, first, last)
    signals += parenthetical_tag(blob, last)
    signals += endorsement(blob, first, last)
    signals += organizations(blob, first, last)
    signals += rhetoric(blob, first, last)
    signals += fec_signal(fec_data)
    signals += wikidata_signal(wikidata_facts or {})
    signals += list(extra_signals or [])

    # de-duplicate identical basis strings
    seen, uniq = set(), []
    for s in signals:
        k = (round(s["value"], 2), s["basis"][:80])
        if k in seen:
            continue
        seen.add(k)
        uniq.append(s)

    if not uniq:
        return {"score": None, "label": "no signal", "confidence": 0.0, "signals": []}

    tw = sum(s["weight"] for s in uniq)
    if tw < 3:
        # Weak, single-source inferences (e.g. one org mention) are not worth a score.
        return {"score": None, "label": "no signal", "confidence": 0.0,
                "signals": uniq, "weak": True}
    val = sum(s["value"] * s["weight"] for s in uniq) / tw
    conf = min(1.0, tw / 14)

    if val <= -0.25:
        label = "leans Democratic"
    elif val >= 0.25:
        label = "leans Republican"
    else:
        label = "mixed / unclear"

    return {"score": round(val, 2), "label": label,
            "confidence": round(conf, 2), "signals": uniq}