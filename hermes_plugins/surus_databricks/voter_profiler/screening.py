"""Batch screening for name-only official lists (no address, no voter-file match).

Input: rows of Last / First / Position [/ Years Filed].
Output: one row per filer with a verdict, confidence, and evidence URLs.

Disambiguation strategy for names with no address:
  query 1 (1 credit):  "First Last" "<County> County" (or "<State>" with no county)
  query 2 (1 credit):  only when query 1 is inconclusive -- "First Last" "<position keywords>"

Verdicts
  confirmed_official  a government (.gov) page or reputable outlet ties the name to the
                      body/role, and no better-matching namesake dominates the results
  likely              LinkedIn or news mention with matching city + plausible role
  ambiguous           common name; multiple plausible people, none corroborated
  no_signal           nothing usable (or only data-broker pages)
"""
import re

import jurisdiction  # Mercury: the place comes from the run, not Milwaukee constants

BROKER_HINTS = ("whitepages", "411.com", "spokeo", "truepeoplesearch", "fastpeoplesearch",
                "radaris", "intelius", "beenverified", "mylife", "zabasearch",
                "cyberbackgroundchecks", "usphonebook", "thatsthem", "nuwber")

OFFICIAL_ROLE_WORDS = ("board", "commission", "commissioner", "committee", "council",
                       "trustee", "supervisor", "member", "chair", "director", "authority")

STOP = set("""the and of for in on at to a an with by from county city board
commission committee council member director""".split())


def position_keywords(position):
    stop = STOP | jurisdiction.stop_words()
    words = [w for w in re.findall(r"[A-Za-z]{4,}", (position or "").lower()) if w not in stop]
    return words[:3]


def is_official_role(position):
    p = (position or "").lower()
    return any(w in p for w in OFFICIAL_ROLE_WORDS)


def name_variants(first, last):
    """Handle 'Anouvong (Toto)' style aliases -- search the legal and the common name."""
    first = (first or "").strip()
    alias = re.search(r"\(([^)]+)\)", first)
    base = re.sub(r"\([^)]*\)", "", first).strip()
    out = [(base, last)]
    if alias and alias.group(1).strip().lower() not in {base.lower(), ""}:
        out.append((alias.group(1).strip(), last))
    return out


def queries_for(first, last, position):
    out = []
    for i, (f, l) in enumerate(name_variants(first, last)):
        label = "county" if i == 0 else "county_alias"
        out.append((label, f'"{f} {l}" {jurisdiction.place()}'))
    kws = position_keywords(position)
    if kws:
        base_first = name_variants(first, last)[0][0]
        out.append(("role", f'"{base_first} {last}" ' + " ".join(kws)))
    return out


def _norm(s):
    return re.sub(r"[^a-z ]", " ", (s or "").lower())


def _mentions_name(text, first, last):
    """True when the page text plausibly refers to this person (surname + first initial/name)."""
    t = _norm(text)
    lname = _norm(last).strip()
    fname = _norm(first).strip()
    if not lname or lname not in t:
        return False
    if not fname:
        return True
    return fname in t or (fname[:1] and re.search(rf"\b{fname[:1]}\b", t))


def _classify(url, title, snippet):
    u = url.lower()
    if any(b in u for b in BROKER_HINTS):
        return "broker"
    if any(g in u for g in jurisdiction.gov_hints()):
        return "gov"
    if any(n in u for n in jurisdiction.news_hints()):
        return "news"
    if "linkedin.com/in" in u:
        return "linkedin"
    if any(s in u for s in ("facebook.com", "instagram.com", "x.com", "twitter.com")):
        return "social"
    return "other"


def screen_person(first, last, position, do_second_query=True, min_score=2):
    """Run the SerpApi queries for one filer and return a verdict."""
    import serpapi

    ev = []
    spent = 0
    verdict = "no_signal"

    for label, q in queries_for(first, last, position):
        if not q:
            continue
        if label == "role" and not do_second_query:
            break
        res = serpapi.google(q, pages=1)
        spent += 1
        if res.get("error"):
            if "hasn't returned any results" in str(res["error"]):
                continue          # Google's null result set -- not a failure
            return {"verdict": "error", "error": res["error"], "evidence": ev, "credits": spent}

        for r in res.get("results", [])[:10]:
            kind = _classify(r["url"], r["title"], r.get("snippet", ""))
            text = f"{r['title']} {r.get('snippet') or ''}"
            matched = any(_mentions_name(text, f, l) for f, l in name_variants(first, last))
            ev.append({"kind": kind, "title": r["title"], "url": r["url"],
                       "snippet": (r.get("snippet") or "")[:200], "query": label,
                       "name_match": matched})

        strong = [e for e in ev if e["kind"] in ("gov", "news") and e["name_match"]]
        if strong:
            verdict = "confirmed_official"
            break
        linked = [e for e in ev if e["kind"] == "linkedin" and e["name_match"]]
        if linked and not do_second_query:
            verdict = "likely"
            break

    if verdict == "no_signal":
        if any(e["kind"] in ("gov", "news") and e["name_match"] for e in ev):
            verdict = "confirmed_official"
        elif any(e["kind"] == "linkedin" and e["name_match"] for e in ev):
            verdict = "likely"
        elif sum(1 for e in ev if e["name_match"]) >= min_score:
            verdict = "ambiguous"
        else:
            verdict = "no_signal"

    return {
        "verdict": verdict,
        "confidence": _confidence(verdict, ev),
        "evidence": ev[:12],
        "gov_urls": [e["url"] for e in ev if e["kind"] == "gov" and e["name_match"]][:3],
        "news_urls": [e["url"] for e in ev if e["kind"] == "news" and e["name_match"]][:3],
        "linkedin_urls": [e["url"] for e in ev if e["kind"] == "linkedin" and e["name_match"]][:2],
        "broker_count": sum(1 for e in ev if e["kind"] == "broker"),
        "credits": spent,
    }


def _confidence(verdict, ev):
    if verdict == "confirmed_official":
        return "high" if any(e["kind"] == "gov" for e in ev) else "medium"
    if verdict == "likely":
        return "low"
    return "none"


def prioritize(rows):
    """Order filers so the ones most likely to be real officials get the budget first."""
    def key(r):
        pos = (r.get("position") or "").lower()
        role = 2 if is_official_role(pos) else 0
        years = len([y for y in (r.get("years") or "").split(",") if y.strip()])
        return (-(role + min(years, 6)), r.get("last", ""), r.get("first", ""))
    return sorted(rows, key=key)


GENERIC_ROLE = {"director", "manager", "coordinator", "administrator", "services",
                "program", "senior", "assistant", "deputy", "chief", "officer"}


def specific_role_words(position):
    return [w for w in position_keywords(position) if w not in GENERIC_ROLE]


def tavily_verify(first, last, position, place=None):
    """Second-pass verification + partisan text using Tavily's extracted page content.

    Returns {verdict, evidence[], texts[]}. Tavily gives page bodies, so a name can be
    confirmed from prose ('Erika Bronikowski, director of retirement plan services')
    rather than a 20-word snippet, and partisan language inside those bodies becomes
    scoreable.
    """
    import tavily

    if not tavily.available():
        return {"verdict": None, "evidence": [], "texts": [], "error": "TAVILY_API_KEY not set"}

    kws = " ".join(position_keywords(position)[:3])
    q = f'"{first} {last}" {place or jurisdiction.place_words()} {kws}'.strip()
    res = tavily.search(q, max_results=8, depth="advanced",
                        exclude_domains=list(DIRECTORY_JUNK))
    if res.get("error"):
        return {"verdict": None, "evidence": [], "texts": [], "error": res["error"]}

    ev, texts, verdict = [], [], None
    for r in res.get("results", []):
        content = r.get("content") or ""
        if not content:
            continue
        kind = _classify(r["url"], r["title"], content)
        matched = any(_mentions_name(f"{r['title']} {content[:4000]}", f, l)
                      for f, l in name_variants(first, last))
        role_words = specific_role_words(position)
        role_hit = bool(role_words) and any(w in content.lower() for w in role_words)
        ev.append({"kind": "tavily_" + kind, "title": r["title"], "url": r["url"],
                   "snippet": content[:300], "query": "tavily",
                   "name_match": matched, "role_match": role_hit})
        texts.append(f"{r['title']}. {content[:4000]}")
        # Upgrade only when the page names the person AND ties them to the specific role
        if matched and role_hit:
            verdict = "confirmed_official"
        elif matched and verdict is None:
            verdict = "likely"

    return {"verdict": verdict, "evidence": ev, "texts": texts, "error": None}


DIRECTORY_JUNK = ["whitepages.com", "411.com", "spokeo.com", "truepeoplesearch.com",
                  "fastpeoplesearch.com", "radaris.com", "intelius.com", "beenverified.com",
                  "mylife.com", "zabasearch.com", "usphonebook.com", "thatsthem.com",
                  "nuwber.com", "smartbackgroundchecks.com", "peoplefinders.com"]


def tavily_partisan(first, last, position, extra_budget=True):
    """Deliberately political queries -- role-focused searches return org charts, not politics.

    Two queries: one for party labels/endorsements, one for advocacy/union alignment.
    """
    import tavily
    if not tavily.available():
        return {"texts": [], "evidence": [], "error": "TAVILY_API_KEY not set"}

    queries = [
        f'"{first} {last}" {jurisdiction.place_words()} Democrat Republican endorsed',
        f'"{first} {last}" {jurisdiction.place_words()} endorsement union progressive conservative',
    ]
    texts, ev, err = [], [], None
    for q in queries:
        res = tavily.search(q, max_results=5, depth="basic",
                            exclude_domains=list(DIRECTORY_JUNK))
        if res.get("error"):
            err = res["error"]
            continue
        for r in res.get("results", []):
            content = r.get("content") or ""
            if not content:
                continue
            matched = any(_mentions_name(f"{r['title']} {content[:4000]}", f, l)
                          for f, l in name_variants(first, last))
            ev.append({"kind": "tavily_" + _classify(r["url"], r["title"], content),
                       "title": r["title"], "url": r["url"],
                       "snippet": content[:300], "query": "partisan",
                       "name_match": matched, "role_match": False})
            if matched:
                texts.append(f"{r['title']}. {content[:4000]}")
    return {"texts": texts, "evidence": ev, "error": err}


ELECTED_HINTS = ("supervisor", "sheriff", "county clerk", "treasurer", "county executive",
                  "register of deeds", "comptroller", "clerk of circuit court", "mayor")
BOARD_HINTS = ("board", "commission", "commissioner", "committee", "authority",
               "council", "trustee", "member")


def classify_role(position):
    """Split the roster into people whose partisanship is a real question vs civil servants.

    Most SEI filers are county employees (directors, analysts, coordinators). Party
    leaning is not a meaningful attribute for a career civil servant, and scoring them
    invites exactly the kind of speculation this tool is supposed to avoid.
    """
    p = (position or "").lower()
    if any(h in p for h in ELECTED_HINTS):
        return "elected"
    if any(h in p for h in BOARD_HINTS):
        return "board_or_commission"
    return "staff"


def summarize(results):
    from collections import Counter
    c = Counter(r["verdict"] for r in results)
    total_credits = sum(r.get("credits", 0) for r in results)
    return {"verdicts": dict(c), "credits_used": total_credits, "n": len(results)}