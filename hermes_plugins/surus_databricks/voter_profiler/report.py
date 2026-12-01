"""Render a profile dict as a readable markdown dossier, and its summary-CSV row."""
import re

import gdelt


def _pct(x):
    return f"{x * 100:.0f}%" if isinstance(x, (int, float)) else "n/a"


def _official_handles(profile):
    facts = (((profile.get("records") or {}).get("entity") or {}).get("facts") or {})
    out = {}
    for key in ("twitter", "facebook", "instagram", "linkedin",
                "youtube_channel", "tiktok", "official_website"):
        for v in facts.get(key, []):
            out.setdefault(key, []).append(str(v).lower())
    return out


def _name_tokens(name):
    n = name.lower().replace(".", "").replace("-", "")
    return {n.replace(" ", ""), n.replace(" ", "_"), "".join(n.split()[-1:]) + "".join(n.split()[:1])}


DATA_BROKERS = ("whitepages.com", "411.com", "fastbackgroundcheck.com", "truepeoplesearch.com",
                "fastpeoplesearch.com", "beenverified.com", "spokeo.com", "radaris.com",
                "intelius.com", "mylife.com", "zabasearch.com", "cyberbackgroundchecks.com",
                "usphonebook.com", "thatsthem.com", "peoplefinders.com", "nuwber.com")


def _source_flag(url):
    """Flag results whose source is unreliable for identity matching."""
    u = url.lower()
    if any(b in u for b in DATA_BROKERS):
        return "⚠ broker"
    if "google.com/goto?url=" in u:
        return "↪ redirect"
    return ""


HANDLE_KEY = {"x_twitter": "twitter", "youtube": "youtube_channel"}
KIND_TAG = {"own-official": "✔ own", "likely": "~ likely theirs", "same-name": "? same name",
            "mention": "· mention"}
KIND_ORDER = ["own-official", "likely", "same-name", "mention"]
SECTION = {"identity": "Web", "news": "Google News", "video": "YouTube",
           "platform_social": "Social media (Facebook, Instagram, X, TikTok, Nextdoor)",
           "platform_linkedin": "LinkedIn", "platform_facebook": "Facebook", "platform_instagram": "Instagram",
           "platform_x_twitter": "X / Twitter", "platform_tiktok": "TikTok", "platform_reddit": "Reddit",
           "platform_youtube": "YouTube channel", "platform_nextdoor": "Nextdoor"}


def _section(label):
    if "_prev_" in label:  # a search under an earlier last name
        base, prev = label.split("_prev_", 1)
        return f"{_section(base)}, as {prev.title()}"
    return SECTION.get(label) or (f'Search: "{label[5:]}"' if label.startswith("term_") else label)


def previous_names_line(p):
    """'SMITH (in the voter file 2024-09-23 to 2025-03-10)' for each earlier last name."""
    out = []
    for x in p.get("previous_names") or [{"last_name": n} for n in p.get("previous_last_names") or []]:
        span = " to ".join(d for d in (x.get("first_seen"), x.get("last_seen")) if d)
        where = (f" (in the voter file {span})" if span
                 else " (from the uploaded list)" if x.get("source") == "upload" else "")
        out.append(f"{x['last_name']}{where}")
    return "; ".join(out)


def voter_match_label(p):
    """'by id, confirmed' / 'by name (unique), unconfirmed' / 'not matched (ambiguous)'."""
    m = p.get("voter_match") or {}
    how = m.get("how")
    if not how:
        return ""
    if how == "id":
        base = "by id"
    elif how in ("unique", "disambiguated"):
        base = f"by name ({how})"
    else:
        return "not matched" + (f" ({how.replace('_', ' ')})" if how != "not matched" else "")
    return f"{base}, {'confirmed' if m.get('confirmed') else 'unconfirmed'}"


def _place_words(person):
    """Words that tie a page to this voter's place: city, "<county> county", ZIP."""
    words = []
    city = (person.get("city") or "").strip().lower()
    if len(city) > 2:
        words.append(city)
    county = (person.get("county") or "").strip().lower()
    if len(county) > 2:
        words.append(county if county.endswith("county") else f"{county} county")
    z = str(person.get("zip") or "")[:5]
    if len(z) == 5 and z.isdigit():
        words.append(z)
    return words


def _has(text, word):
    return re.search(r"(?<![a-z0-9])" + re.escape(word) + r"(?![a-z0-9])", text) is not None


def hit_kind(label, result, profile):
    """Whose page is this? own-official (a Wikidata handle), likely (their name and
    their place), same-name (the name but not their place: maybe a namesake), or mention."""
    p = profile["person"]
    url = (result.get("url") or "").lower()
    text = f"{result.get('title') or ''} {result.get('snippet') or ''}".lower()
    for hs in _official_handles(profile).values():
        for h in hs:
            h = h.replace("https://", "").replace("http://", "").strip("/")
            if len(h) > 3 and h in url:
                return "own-official"
    first = (p.get("first_name") or "").lower()
    lasts = [x.lower() for x in [p.get("last_name") or "", *(p.get("previous_last_names") or [])] if x]
    named = any(_has(text, last) and (not first or _has(text, first)) for last in lasts) or any(
        len(tok) > 5 and tok in url for last in lasts for tok in _name_tokens(f"{first} {last}"))
    if not named:
        return "mention"
    placed = any(_has(text, w) or (not w.isdigit() and w.replace(" ", "") in url) for w in _place_words(p))
    return "likely" if placed else "same-name"


def web_hits(profile):
    """Every non-broker web result with its kind, in plan order."""
    out = []
    for label, res in (profile.get("web") or {}).items():
        if isinstance(res, dict):
            for r in res.get("results") or []:
                if r.get("url") and _source_flag(r["url"]) != "⚠ broker":
                    out.append((label, r, hit_kind(label, r, profile)))
    return out


def summary_row(profile):
    """One line of the dossier summary CSV."""
    p = profile.get("person") or {}
    s = profile.get("partisanship") or {}
    fec = profile.get("fec") or {}
    rec = profile.get("records") or {}
    hits = web_hits(profile)
    theirs = ("own-official", "likely")
    likely = list(dict.fromkeys(r["url"] for _, r, k in hits if k in theirs))
    social = list(dict.fromkeys(r["url"] for lbl, r, k in hits if lbl.startswith("platform_") and k in theirs))
    return {
        "state_file_id": p.get("state_file_id", ""), "external_id": p.get("external_id") or p.get("voter_id", ""),
        "name": p.get("full_name"), "age": p.get("age", ""), "city": p.get("city"), "county": p.get("county", ""),
        "state": p.get("state"), "voter_match": voter_match_label(p),
        "previous_last_names": " | ".join(p.get("previous_last_names") or []),
        "registered_party": p.get("registered_party"),
        "co_residents": len((profile.get("household") or {}).get("co_residents") or []),
        "wikidata": (rec.get("entity") or {}).get("qid", "") if rec.get("status") == "matched" else "",
        "fec_dem": fec.get("dem_total", 0), "fec_rep": fec.get("rep_total", 0),
        "news_mentions": ((profile.get("news") or {}).get("stats") or {}).get("count", 0),
        "likely_theirs": len(likely), "same_name_only": sum(1 for _, _, k in hits if k == "same-name"),
        "social_profiles": " | ".join(social[:5]), "top_links": " | ".join(likely[:5]),
        "score": s.get("score"), "label": s.get("label"), "confidence": s.get("confidence"),
        "caveats": " | ".join(profile.get("caveats") or []),
    }


def render(profile) -> str:
    p = profile["person"]
    s = profile.get("partisanship") or {}
    rec = profile.get("records") or {}
    news = profile.get("news") or {}
    web = profile.get("web") or {}
    tl = profile.get("timeline") or {}
    tone = profile.get("tone") or {}
    co = profile.get("co_occurring") or []

    L = []
    L.append(f"# {p['full_name']}\n")
    meta = [f"**Voter ID:** {p['voter_id']}" if p.get("voter_id") else None,
            f"**State file ID:** {p['state_file_id']}" if p.get("state_file_id") else None,
            f"**Location:** {p['city']}, {p['state']} {p['zip']}".strip(),
            f"**Age:** {p['age']}" if p.get("age") else None,
            f"**Gender:** {p['gender']}" if p.get("gender") else None]
    L.append(" · ".join(m for m in meta if m) + "\n")
    if p.get("voter_match"):
        L.append(f"**Voter-file match:** {voter_match_label(p)} — {p['voter_match'].get('detail', '')}\n")
    if p.get("previous_last_names"):
        L.append(f"**Earlier last name:** {previous_names_line(p)}\n")

    if rec.get("status") == "matched":
        ent = rec["entity"]
        L.append("## Identity / public record\n")
        L.append(f"**Wikidata:** [{ent['qid']}](https://www.wikidata.org/wiki/{ent['qid']}) — {ent.get('label')} ({ent.get('description')})\n")
        if rec.get("wikipedia", {}).get("extract"):
            L.append(f"> {rec['wikipedia']['extract']}\n")
        for k, v in (ent.get("facts") or {}).items():
            L.append(f"- **{k.replace('_', ' ').title()}:** {', '.join(str(x) for x in v)}")
        L.append("")

    L.append("## Political profile\n")
    L.append(f"- **Registration (voter file):** {p.get('registered_party') or 'n/a'}"
             f" — registered {p.get('reg_date') or 'n/a'}")
    L.append(f"- **Turnout:** generals {p.get('turnout_generals') or 'n/a'}, "
             f"primaries {p.get('turnout_primaries') or 'n/a'}")
    L.append(f"- **Precinct:** {p.get('precinct') or 'n/a'} ({p.get('county') or ''} County); "
             f"CD-{p.get('congressional_district') or '?'}, "
             f"SD-{p.get('state_senate_district') or '?'}, "
             f"HD-{p.get('state_house_district') or '?'}")
    L.append(f"- **Household:** {p.get('household_parties') or 'n/a'}")

    fec = profile.get("fec") or {}
    if fec.get("skipped"):
        L.append(f"\n**FEC contributions:** not run ({fec.get('reason') or 'skipped'}).")
    elif fec.get("error"):
        L.append(f"\n**FEC contributions:** lookup FAILED ({fec['error']}) — treat as "
                 f"unknown, not as \"no donations\".")
    elif fec.get("records"):
        L.append(f"\n**FEC contributions:** {len(fec['records'])} records, "
                 f"${fec['total']:,.0f} total "
                 f"(DEM ${fec['dem_total']:,.0f} / REP ${fec['rep_total']:,.0f})")
        if fec.get("employers"):
            L.append(f"- Employers reported: {', '.join(fec['employers'][:8])}")
        if fec.get("occupations"):
            L.append(f"- Occupations reported: {', '.join(fec['occupations'][:8])}")
        L.append("\n| Date | Amount | Committee | Party |\n|---|---|---|---|")
        for r in fec["records"][:15]:
            L.append(f"| {r['date']} | ${r['amount']:,.0f} | {r['committee'][:48]} | "
                     f"{r['committee_party'] or '—'} |")
    else:
        L.append("\n**FEC contributions:** none found for this name/city (common for "
                 "people who never gave federally).")

    L.append("\n### Partisanship score\n")
    if s.get("score") is not None:
        L.append(f"**{s['score']:+.2f}** ({s['label']}) — confidence {_pct(s['confidence'])}\n")
        for sig in s.get("signals", []):
            L.append(f"- `{sig['value']:+.2f}` × w{sig['weight']} — {sig['basis']}")
    else:
        L.append("_No scoring signals available._")
    L.append("\n_Scale: −1.0 strong Democratic … +1.0 strong Republican. "
             "Weights: registration 6, FEC 5–8, household 2._\n")

    hh = profile.get("household") or {}
    if hh:
        L.append("## Household linkage (voter file only)\n")
        L.append(f"- **Address key:** `{hh.get('address_key') or 'n/a'}`")
        if hh.get("co_residents"):
            L.append("\n| Co-resident | Age | Gender | Party | Registered | Surname | Signal |")
            L.append("|---|---|---|---|---|---|---|")
            for c in hh["co_residents"]:
                sig = ("different surname" if not c["same_surname"] else "same surname")
                if c["age_gap"] is not None:
                    sig += f", {c['age_gap']}y gap"
                L.append(f"| {c['name']} | {c['age']} | {c['gender']} | {c['party']} | "
                         f"{c['registered']} | {c['surname_display']} | {c['classification']}: {sig} |")
        else:
            L.append("\n- No other records at this address in the file.")
        if hh.get("surname_spelling_variants"):
            L.append("\n**Surname spelling variants elsewhere in file:** "
                     + ", ".join(f"{v['name']} ({v['address']})" for v in hh["surname_spelling_variants"][:6]))
        L.append(f"\n_{hh.get('method', '')}_\n")

    L.append("## News footprint (GDELT)\n")
    if news.get("error"):
        L.append(f"_GDELT lookup FAILED ({news['error']}) — news coverage is unknown, not absent._\n")
    else:
        st = news.get("stats") or {}
        L.append(f"- **Articles:** {st.get('count', 0)} across {st.get('unique_domains', 0)} outlets "
                 f"(article list covers GDELT's rolling recent window — see span below; the "
                 f"timeline below is the 5-year series)")
        if st.get("date_range"):
            L.append(f"- **Span:** {st['date_range']['earliest']} → {st['date_range']['latest']}")
        if st.get("countries"):
            L.append(f"- **Source countries:** " + ", ".join(f"{c} ({n})" for c, n in st["countries"][:6]))
        if tl.get("series"):
            pts = tl["series"][0]["points"]
            spark = gdelt.ascii_sparkline(pts)
            if spark:
                L.append(f"- **Volume, 5y:** `{spark}`")
        if tone.get("average_tone") is not None:
            L.append(f"- **Average tone:** {tone['average_tone']:+.2f} "
                     f"(neg {tone['buckets'].get('negative', 0) + tone['buckets'].get('very_negative', 0)} / "
                     f"pos {tone['buckets'].get('positive', 0) + tone['buckets'].get('very_positive', 0)})")
        if st.get("top_domains"):
            L.append("\n**Top outlets:** " + ", ".join(f"{d} ({n})" for d, n in st["top_domains"][:8]))
        if co:
            L.append("\n**Co-occurring terms:** " + ", ".join(f"{c['term']} ({c['count']})" for c in co[:15]))
        if news.get("articles"):
            L.append("\n**Recent coverage:**")
            for a in news["articles"][:10]:
                L.append(f"- [{a['title'][:90]}]({a['url']}) — {a['domain']}, {a.get('seendate', '')}")

    L.append("\n## Web, news and social media\n")
    if web:
        for label, res in web.items():
            if isinstance(res, dict) and res.get("results"):
                shown = [r for r in res["results"] if r.get("url") and _source_flag(r["url"]) != "⚠ broker"]
                hidden = len(res["results"]) - len(shown)
                kinds = [hit_kind(label, r, profile) for r in shown]
                L.append(f"\n**{_section(label)}** ({len(res['results'])}) — likely theirs "
                         f"{kinds.count('likely') + kinds.count('own-official')} · same name only "
                         f"{kinds.count('same-name')} · other {kinds.count('mention')}")
                ranked = sorted(zip(shown, kinds), key=lambda rk: KIND_ORDER.index(rk[1]))
                for r, k in ranked[:8]:
                    snip = (r.get("snippet") or "")[:140]
                    tags = [KIND_TAG[k]] + ([_source_flag(r["url"])] if _source_flag(r["url"]) else [])
                    title = (r.get("title") or r["url"])[:80]
                    L.append(f"- [{' | '.join(tags)}] [{title}]({r['url']}) — {snip}")
                if hidden:
                    L.append(f"- _({hidden} data-broker hit(s) suppressed — see caveats)_")
            elif isinstance(res, dict) and res.get("error"):
                L.append(f"\n**{_section(label)}:** lookup FAILED — {res['error']} (unknown, not \"nothing found\")")
    else:
        L.append("_Web search skipped._")

    caveats = list(profile.get("caveats") or [])
    broker_hits = sum(1 for res in (web or {}).values()
                      if isinstance(res, dict)
                      for r in res.get("results", [])
                      if _source_flag(r.get("url", "")) == "⚠ broker")
    if broker_hits:
        caveats.append(
            f"{broker_hits} result(s) came from data-broker aggregators (Whitepages/411/Spokeo-class "
            f"sites). Those pages match on surname and city, not identity — do not treat them as "
            f"facts about this person.")
    if caveats:
        L.append("\n## Caveats\n")
        for c in caveats:
            L.append(f"- {c}")

    L.append("\n---\n_Generated by voter-profiler from the voter file and public sources. "
             "Not an FCRA consumer report: not for employment, credit, housing or insurance decisions._")
    return "\n".join(L)