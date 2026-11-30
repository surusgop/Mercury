"""Ballotpedia lookup -- the best structured source for local officials.

Ballotpedia lists each candidate's party and office. Two things matter:

  * Milwaukee County Board races are tagged "(Nonpartisan)" -- that is a REAL answer
    ("we know their party is not on the ballot"), not a missing value.
  * When someone has also run for a partisan office (state Assembly, Senate), that
    race carries an explicit party tag, which is the strongest evidence available
    for a local official's leaning.

Fetched through Tavily (page content), so no scraping and no separate key.
"""
import re

PARTY_TAGS = ("Democratic", "Republican", "Independent", "Nonpartisan",
              "Libertarian", "Green", "Constitution")

PARTY_SCORE = {"democratic": -0.9, "republican": 0.9, "libertarian": 0.3,
               "green": -0.6, "constitution": 0.7, "independent": 0.0,
               "nonpartisan": 0.0}


def _tag_near_name(text, first, last, window=200):
    """Find a party tag in the SAME table row as the name.

    Ballotpedia renders rows as: '| Sheldon Wasserman Incumbent | Milwaukee County
    Board of Supervisors District 3) | Nonpartisan | Won General | | John Eckblad ...'
    The tag sits ~60 chars after the name, and the next candidate's row starts with
    '| |'. Cutting there is what stops one candidate's 'Green' tag being attached to
    the candidate above them.
    """
    tags = []
    for m in re.finditer(re.escape(f"{first} {last}"), text or "", re.I):
        seg = (text or "")[m.end():m.end() + window]
        boundary = len(seg)
        for cut in ("| |", "\n\n"):
            idx = seg.find(cut)
            if idx != -1:
                boundary = min(boundary, idx)
        seg = seg[:boundary]
        for t in PARTY_TAGS:
            if re.search(rf"\b{t}\b", seg, re.I):
                tags.append(t)
                break
    return tags


def _profile_url(url, first, last):
    """True when the Ballotpedia URL is this person's own profile page."""
    path = (url or "").lower().split("ballotpedia.org", 1)[-1]
    l = re.sub(r"[^a-z]", "", last.lower())
    f = re.sub(r"[^a-z]", "", first.lower())
    flat = re.sub(r"[^a-z]", "", path)
    return bool(l) and l in flat and (not f or f[:4] in flat)


def lookup(first, last, max_results=5, context=None, role_words=None):
    """Return {tags, party, score, weight, basis, nonpartisan_only, urls, error}.

    A profile page must also be ABOUT this person's context. Matching only on the
    URL name is how 'Sean Hayes' (county facilities director) collected the actor's
    Libertarian tag and 'Scott Brown' picked up the ex-senator's Republican one.
    """
    import tavily
    if not tavily.available():
        return {"error": "TAVILY_API_KEY not set", "tags": []}
    if context is None:  # Mercury: the run's county (or state), never no guard at all
        import jurisdiction
        context = jurisdiction.context_word()

    res = tavily.search(f'"{first} {last}" ballotpedia', max_results=max_results,
                        depth="basic", include_domains=["ballotpedia.org"])
    if res.get("error"):
        return {"error": res["error"], "tags": []}

    per_page, urls = {}, []
    for r in res.get("results", []):
        u = r.get("url") or ""
        if "ballotpedia.org" not in u:
            continue
        urls.append(u)
        content = r.get("content", "") or ""
        tags = _tag_near_name(content, first, last)
        if tags:
            per_page[u] = {"tags": tags, "content": content}

    if not per_page:
        return {"tags": [], "party": None, "score": None, "weight": 0,
                "basis": None, "nonpartisan_only": False, "urls": urls}

    def in_context(info):
        low = info["content"].lower()
        if context and context not in low:
            return False
        words = [w for w in (role_words or []) if len(w) > 4]
        return (not words) or any(w in low for w in words)

    own = [u for u in per_page if _profile_url(u, first, last) and in_context(per_page[u])]
    if own:
        pool = [t for u in own for t in per_page[u]["tags"]]
        note, weight_cap = "own profile page", 6
    else:
        # With no context-confirmed profile page, only accept tags from pages that
        # mention the jurisdiction; otherwise the page is about a namesake.
        ctx_pages = [u for u in per_page if in_context(per_page[u])]
        if not ctx_pages:
            return {"tags": [], "party": None, "score": None, "weight": 0,
                    "basis": f"Ballotpedia hits were namesakes (no {context.title()} context)",
                    "nonpartisan_only": False, "urls": urls}
        counts = {}
        for u in ctx_pages:
            for t in per_page[u]["tags"]:
                counts[t] = counts.get(t, 0) + 1
        strong = {t: c for t, c in counts.items() if c >= 2}
        src = strong or counts
        pool = list(src)
        note, weight_cap = "statewide table, unverified", 1

    tags = pool
    partisan = [t for t in pool if t.lower() != "nonpartisan"]
    if partisan:
        party = max(set(partisan), key=partisan.count)
        weight = 1 if party.lower() == "independent" else weight_cap
        return {"tags": tags, "party": party,
                "score": PARTY_SCORE.get(party.lower(), 0.0), "weight": weight,
                "basis": f"Ballotpedia ({note}): {first} {last} ({party}) — {(own or urls)[0]}",
                "nonpartisan_only": False, "urls": urls}

    return {"tags": tags, "party": "Nonpartisan", "score": 0.0, "weight": 1,
            "basis": f"Ballotpedia ({note}): {first} {last} listed Nonpartisan — {(own or urls)[0]}",
            "nonpartisan_only": True, "urls": urls}


def signal(first, last):
    """Shape a Ballotpedia result for partisan.score()."""
    r = lookup(first, last)
    if r.get("error") or not r.get("tags") or r.get("nonpartisan_only"):
        return []
    return [{"value": r["score"], "weight": r["weight"], "basis": r["basis"]}]