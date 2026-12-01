"""Household / address linkage inside a voter file you already license.

Why this exists: the useful question behind "did she change her name?" is
"who else lives at this address, and does a record there look like the same
person under a different surname?" That answer is already in the voter file --
L2 ships household composition fields and every record carries a residence
address and registration date. Linking records by address needs no marriage
certificates, no property deeds, and no new personal data.

What this does NOT do: infer a maiden name, or resolve an identity to a
different person. It reports co-residents and surname variants at one address
so a human can judge. Everything below is a heuristic on licensed data, and
the output is labelled as such.
"""
import re

SUFFIXES = {
    "st": "street", "street": "street", "dr": "drive", "drive": "drive",
    "rd": "road", "road": "road", "ave": "avenue", "avenue": "avenue",
    "ln": "lane", "lane": "lane", "ct": "court", "court": "court",
    "blvd": "boulevard", "boulevard": "boulevard", "pl": "place", "place": "place",
    "cir": "circle", "circle": "circle", "ter": "terrace", "terrace": "terrace",
    "pkwy": "parkway", "parkway": "parkway", "way": "way", "trl": "trail",
    "hwy": "highway", "sq": "square",
}

DIRECTIONS = {"n": "north", "s": "south", "e": "east", "w": "west",
              "ne": "northeast", "nw": "northwest", "se": "southeast", "sw": "southwest"}


def normalize_address(line):
    """Normalize a street address for grouping: case, punctuation, suffixes, units."""
    if not line:
        return ""
    s = line.lower().strip()
    # drop unit/apartment designators entirely -- they don't change the residence
    s = re.sub(r"\b(apt|apartment|unit|ste|suite|#)\s*[\w\-]+", " ", s)
    s = re.sub(r"[.,]", " ", s)
    tokens = [t for t in re.split(r"\s+", s) if t]
    out = []
    for t in tokens:
        out.append(SUFFIXES.get(t, DIRECTIONS.get(t, t)))
    return " ".join(out)


def surname_key(last_name):
    """Collapse spelling variants: O'Connor / Oconnor / O CONNOR -> oconnor."""
    return re.sub(r"[^a-z]", "", (last_name or "").lower())


def load_records(path):
    import parsers
    return list(parsers.parse_file(path))


def households(records):
    """Group records by normalized address; return {address: [record, ...]}."""
    groups = {}
    for r in records:
        key = normalize_address(r.get("address"))
        if not key:
            continue
        groups.setdefault(key, []).append(r)
    return groups


def co_residents(person, records, generation_gap=16):
    """Records at the same address, annotated for a human reader by age alone:

      same_generation     both adults, under `generation_gap` years apart (a partner,
                          sibling or roommate -- the file can't tell which)
      older_generation    at least `generation_gap` years older (a parent, say)
      younger_generation  at least `generation_gap` years younger (a child, say)
      co_resident         an age is missing, or a minor within the gap
    """
    addr = normalize_address(person.get("address"))
    if not addr:
        return {"address_key": "", "matches": []}

    try:
        p_age = int(person.get("age") or 0)
    except ValueError:
        p_age = 0

    out = []
    for r in records:
        if normalize_address(r.get("address")) != addr:
            continue
        if r.get("voter_id") and r["voter_id"] == person.get("voter_id"):
            continue
        try:
            r_age = int(r.get("age") or 0)
        except ValueError:
            r_age = 0

        same_surname = surname_key(r.get("last_name")) == surname_key(person.get("last_name"))
        gap = abs(p_age - r_age) if (p_age and r_age) else None
        if gap is None:
            classification = "co_resident"
        elif gap >= generation_gap:
            classification = "older_generation" if r_age > p_age else "younger_generation"
        elif p_age >= 18 and r_age >= 18:
            classification = "same_generation"
        else:
            classification = "co_resident"
        out.append({
            "voter_id": r.get("voter_id"),
            "name": r.get("full_name"),
            "surname_display": r.get("last_name"),
            "age": r.get("age"),
            "gender": r.get("gender"),
            "party": r.get("registered_party"),
            "registered": r.get("reg_date"),
            "same_surname": same_surname,
            "age_gap": gap,
            "classification": classification,
        })

    out.sort(key=lambda x: (x["classification"] != "same_generation", x["age_gap"] or 99))
    return {"address_key": addr, "count": len(out), "matches": out}


def surname_variants(records, last_name):
    """Records anywhere in the file whose surname is a close variant (spelling only).

    Note: this matches SPELLING variants of the same surname, not a different
    surname from a name change. It is not a maiden-name inference.
    """
    target = surname_key(last_name)
    if not target:
        return []
    hits = []
    for r in records:
        k = surname_key(r.get("last_name"))
        if not k or k == target:
            continue
        # cheap edit-distance-1 style check on the letters
        if len(k) == len(target) and sum(a != b for a, b in zip(k, target)) <= 1:
            hits.append({"voter_id": r.get("voter_id"), "name": r.get("full_name"),
                         "surname": r.get("last_name"), "address": r.get("address")})
        elif abs(len(k) - len(target)) == 1 and k[1:] == target[1:]:
            hits.append({"voter_id": r.get("voter_id"), "name": r.get("full_name"),
                         "surname": r.get("last_name"), "address": r.get("address")})
    return hits[:20]


def analyze(person, records):
    """Full household analysis for one person against the whole file."""
    cr = co_residents(person, records)
    return {
        "address_key": cr["address_key"],
        "co_residents": cr["matches"],
        "surname_spelling_variants": surname_variants(records, person.get("last_name")),
        "method": ("Address-level linkage within the licensed voter file only. "
                   "Co-residents are not proof of marriage, and a different surname "
                   "at the same address is not proof of a name change -- roommates, "
                   "relatives, and recent movers look identical to this method."),
    }