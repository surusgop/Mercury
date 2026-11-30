"""Render a profile dict as a readable markdown dossier."""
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


def _account_kind(label, url, profile):
    """Classify a platform-sweep hit: the subject's own account vs a mention."""
    key = label.replace("platform_", "")
    key = HANDLE_KEY.get(key, key)
    u = url.lower()
    handles = _official_handles(profile)
    for h in handles.get(key, []) + handles.get("official_website", []):
        if h and len(h) > 3 and h.replace("https://", "").replace("http://", "") in u:
            return "own-official"
    for tok in _name_tokens(profile["person"]["full_name"]):
        if len(tok) > 5 and tok in u:
            return "own-likely"
    return "mention"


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
            f"**Location:** {p['city']}, {p['state']} {p['zip']}".strip(),
            f"**Age:** {p['age']}" if p.get("age") else None,
            f"**Gender:** {p['gender']}" if p.get("gender") else None,
            f"**Mode:** {profile.get('mode', 'private')}"]
    L.append(" · ".join(m for m in meta if m) + "\n")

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
        L.append("\n**FEC contributions:** not run (private mode defaults to voter-file "
                 "only; add `--enrich` to query FEC).")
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
    if news.get("skipped"):
        L.append("_Not run — private mode defaults to voter-file only; add `--enrich` "
                 "to query GDELT/FEC._\n")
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

    L.append("\n## Web presence\n")
    if web:
        for label, res in web.items():
            if isinstance(res, dict) and res.get("results"):
                L.append(f"\n**{label}** ({len(res['results'])})")
                if label.startswith("platform_"):
                    kinds = {}
                    listing = res["results"]
                    if not label.startswith("platform_"):
                        # Broker aggregator pages match surname+city, not identity;
                        # they're counted in the caveats rather than listed as hits.
                        listing = [r for r in listing if _source_flag(r.get("url", "")) != "⚠ broker"]
                    for r in listing[:5]:
                        k = _account_kind(label, r["url"], profile)
                        kinds[k] = kinds.get(k, 0) + 1
                    L.append(f"_own account {kinds.get('own-official', 0)} (Wikidata handle) · "
                             f"likely own {kinds.get('own-likely', 0)} · "
                             f"third-party mentions {kinds.get('mention', 0)}_")
                shown = [r for r in res["results"] if _source_flag(r["url"]) != "⚠ broker"]
                hidden = len(res["results"]) - len(shown)
                for r in shown[:5]:
                    snip = (r.get("snippet") or "")[:140]
                    tags = []
                    if label.startswith("platform_"):
                        k = _account_kind(label, r["url"], profile)
                        tags.append({"own-official": "✔ own", "own-likely": "~ own",
                                     "mention": "· mention"}[k])
                    sf = _source_flag(r["url"])
                    if sf:
                        tags.append(sf)
                    prefix = f"[{' | '.join(tags)}] " if tags else ""
                    L.append(f"- {prefix}[{r['title'][:80]}]({r['url']}) — {snip}")
                if hidden:
                    L.append(f"- _({hidden} data-broker hit(s) suppressed — see caveats)_")
            elif isinstance(res, dict) and res.get("error"):
                L.append(f"\n**{label}:** error — {res['error']}")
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

    L.append("\n---\n_Generated by voter-profiler from public records. "
             "Not an FCRA consumer report; no marriage, property, or other "
             "personal-records lookup was performed._")
    return "\n".join(L)