"""Render a profile dict as a readable markdown dossier, and its summary-CSV row."""
import re

import gdelt
import webhits


def _pct(x):
    return f"{x * 100:.0f}%" if isinstance(x, (int, float)) else "n/a"


SEARCH_NAME = {"identity": "Web", "news": "Google News", "video": "YouTube", "platform_social": "Social media",
               "platform_linkedin": "LinkedIn", "platform_facebook": "Facebook", "platform_instagram": "Instagram",
               "platform_x_twitter": "X / Twitter", "platform_tiktok": "TikTok", "platform_reddit": "Reddit",
               "platform_youtube": "YouTube channels", "platform_nextdoor": "Nextdoor"}
TAG = {"own": "✔ own account", "likely": "likely theirs", "same name": "same name"}
SHOW = 10  # hits shown per group; the JSON has them all


def _search_name(label):
    if "_prev_" in label:  # a search under an earlier last name
        base, prev = label.split("_prev_", 1)
        return f"{_search_name(base)}, as {prev.title()}"
    return SEARCH_NAME.get(label) or (f'Extra term "{label[5:]}"' if label.startswith("term_") else label)


def _md(text, n):
    """Text safe inside a markdown line or link label, cut to n characters."""
    s = re.sub(r"\s+", " ", str(text or "")).replace("[", "(").replace("]", ")").replace("|", "/").strip()
    return s if len(s) <= n else s[:n - 1].rstrip() + "…"


def _hit_line(h, indent=""):
    tags = [TAG.get(h.get("match"), h.get("match") or "")] + ([f"as {h['as']}"] if h.get("as") else [])
    where = " — ".join(x for x in (h.get("source"), h.get("date")) if x)
    line = (f"{indent}- [{' · '.join(tags)}] "
            + (f"**{h['handle']}** " if h.get("handle") else "")
            + f"[{_md(h.get('title'), 90)}]({h['url']})"
            + (f" ({_md(where, 40)})" if where else "")
            + (f" — {_md(h.get('snippet'), 160)}" if h.get("snippet") else ""))
    if h.get("warning"):
        line += f"\n{indent}  - ⚠ {h['warning']}"
    return line


def _hit_lines(hits, indent=""):
    out = [_hit_line(h, indent) for h in hits[:SHOW]]
    if len(hits) > SHOW:
        out.append(f"{indent}- _…and {len(hits) - SHOW} more in the JSON._")
    return out


def _query_text(q):
    return _md(re.sub(r"\s+-site:\S+", "", str(q or "")), 120)


def render_web(profile):
    """The dossier's web, news and social-media section, grouped by where each page lives."""
    web = webhits.section(profile)
    p = profile.get("person") or {}
    L = ["\n## Web, news and social media\n"]
    if not web.get("searches"):
        return L + ["_Web search skipped._"]
    hits = webhits.all_hits(web)
    first = (p.get("first_name") or "").title()
    names = [p.get("full_name") or ""] + [f"{first} {x.title()}" for x in p.get("previous_last_names") or []]
    gone = web.get("removed") or {}
    left_out = [f"{n} {what}" for n, what in (
        (gone.get("people_search"), "people-search page(s)"), (gone.get("other_people"), "page(s) about other people"),
        (gone.get("age_does_not_fit"), "page(s) giving an age that doesn't fit")) if n]
    L.append(f"{len(hits)} page(s) name {' or '.join(n for n in names if n.strip())}."
             + (f" Left out: {', '.join(left_out)}." if left_out else ""))
    failed = [s for s in web["searches"] if s.get("error")]
    if failed:
        L.append(f"\n**{len(failed)} search(es) FAILED** ({', '.join(_search_name(s['search']) for s in failed)}): "
                 "what they cover is unknown, not empty.")

    L.append("\n### Social media\n")
    social = web.get("social") or {}
    for plat, on in social.items():
        L.append(f"**{plat}**")
        profiles = [h for h in on if h.get("kind") == "profile"]
        mentions = [h for h in on if h.get("kind") != "profile"]
        if profiles:
            L.append("- Accounts:")
            L += _hit_lines(profiles, "  ")
        if mentions:
            L.append("- Posts and pages that mention them:")
            L += _hit_lines(mentions, "  ")
        L.append("")
    empty = [x for x in web.get("social_searched") or [] if x not in social]
    if not social:
        L.append("_Nothing on social media names them._")
    if empty:
        L.append(f"_Searched, nothing found: {', '.join(empty)}._")

    L.append("\n### News\n")
    L += _hit_lines(web.get("news") or []) or ["_No news stories name them._"]
    L.append("\n### Other pages\n")
    L += _hit_lines(web.get("pages") or []) or ["_No other pages name them._"]

    L.append("\n### Searches run\n")
    L.append("| Search | Query | Results | About them |\n|---|---|---|---|")
    for s in web["searches"]:
        q = f"`{_query_text(s.get('query'))}`"
        if s.get("fallback"):
            q += f", then without the place: `{_query_text(s['fallback'])}`"
        kept = f"FAILED: {_md(s['error'], 60)}" if s.get("error") else str(s.get("kept", 0))
        L.append(f"| {_search_name(s['search'])} | {q} | {s.get('results', 0)} | {kept} |")
    return L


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


def summary_row(profile):
    """One line of the dossier summary CSV."""
    p = profile.get("person") or {}
    s = profile.get("partisanship") or {}
    fec = profile.get("fec") or {}
    rec = profile.get("records") or {}
    web = webhits.section(profile)
    hits = webhits.all_hits(web)
    theirs = ("own", "likely")
    likely = list(dict.fromkeys(h["url"] for h in hits if h["match"] in theirs))
    on_social = [h for hs in (web.get("social") or {}).values() for h in hs if h["match"] in theirs]
    social = list(dict.fromkeys(h["url"] for h in sorted(on_social, key=lambda h: h.get("kind") != "profile")))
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
        "likely_theirs": len(likely), "same_name_only": sum(1 for h in hits if h["match"] == "same name"),
        "social_profiles": " | ".join(social[:5]), "top_links": " | ".join(likely[:5]),
        "score": s.get("score"), "label": s.get("label"), "confidence": s.get("confidence"),
        "caveats": " | ".join(profile.get("caveats") or []),
    }


def render(profile) -> str:
    p = profile["person"]
    s = profile.get("partisanship") or {}
    rec = profile.get("records") or {}
    news = profile.get("news") or {}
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
                         f"{c['registered']} | {c['surname_display']} | {c['classification'].replace('_', ' ')}: {sig} |")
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

    L += render_web(profile)

    caveats = list(profile.get("caveats") or [])
    if caveats:
        L.append("\n## Caveats\n")
        for c in caveats:
            L.append(f"- {c}")

    L.append("\n---\n_Generated by voter-profiler from the voter file and public sources. "
             "Not an FCRA consumer report: not for employment, credit, housing or insurance decisions._")
    return "\n".join(L)