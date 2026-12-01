"""What the web, news and social-media searches found about one voter.

A search returns far more than the voter: people-search sites, other people who
share the last name, and namesakes elsewhere. `organize` keeps a result only when

  * it is not a people-search or data-broker site (those are counted, never shown);
  * its title, snippet or address names the voter: the first name with the current
    or an earlier last name, up to two middle names or initials between them
    ("Ann M. Lee", "Lee, Ann"; "O'Neill" matches ONEILL); and
  * an age or birth year given next to the name doesn't rule the voter out
    ("Ann Lee, age 55" is someone else when the voter is 29).

What is left is grouped by where it lives -- each social platform (the voter's own
profiles first, then posts that mention them), news, and other pages -- with
repeats across searches merged, and marked:

  own        the address holds a handle from the voter's Wikidata entry
  likely     the name and the voter's city, county or ZIP appear
  same name  the name appears but not the place: often a namesake elsewhere

A page found under a name that someone else at the voter's address also has (a
parent the voter is named after, say) carries a warning that it may be about them,
is never more than "same name" (the place can't tell them apart), and is listed
last -- unless it also gives the voter's current last name, as a wedding page
under a maiden name does.
"""
import re
import time
import unicodedata
from urllib.parse import parse_qs, unquote, urlsplit

# People-search and data-broker sites. They match on a surname and a town, not a
# person, and dossiers leave them out entirely.
PEOPLE_SEARCH = (
    "whitepages.com", "truepeoplesearch.com", "fastpeoplesearch.com", "fastbackgroundcheck.com",
    "usphonebook.com", "spokeo.com", "radaris.com", "beenverified.com", "peoplefinders.com",
    "mylife.com", "411.com", "411locate.com", "addresses.com", "advancedbackgroundchecks.com",
    "anywho.com", "backgroundcheck.run", "checkpeople.com", "clustrmaps.com", "contactout.com",
    "cyberbackgroundchecks.com", "familytreenow.com", "freepeopledirectory.com", "golookup.com",
    "idcrawl.com", "information.com", "instantcheckmate.com", "intelius.com", "locatefamily.com",
    "neighbor.report", "nuwber.com", "officialusa.com", "peekyou.com", "peoplebyname.com",
    "peoplelooker.com", "peoplesearchnow.com", "peoplesmart.com", "peoplewhiz.com", "persopo.com",
    "privateeye.com", "publicrecordsnow.com", "rehold.com", "rocketreach.co", "searchpeoplefree.com",
    "signalhire.com", "smartbackgroundchecks.com", "socialcatfish.com", "spytox.com", "thatsthem.com",
    "truthfinder.com", "usa-people-search.com", "ussearch.com", "veripages.com", "voterrecords.com",
    "zabasearch.com", "zoominfo.com",
)
QUERY_EXCLUDES = PEOPLE_SEARCH[:10]  # the ones that crowd results most; the rest are filtered after

# (name, domains, the address of a person's own account on it)
PLATFORMS = (
    ("Facebook", ("facebook.com", "fb.com"), r"^/(?:people/[^/]+/\d+|profile\.php|[\w.\-]+)/?$"),
    ("Instagram", ("instagram.com",), r"^/[\w.]+/?$"),
    ("X / Twitter", ("x.com", "twitter.com"), r"^/\w+/?$"),
    ("TikTok", ("tiktok.com",), r"^/@[\w.\-]+/?$"),
    ("LinkedIn", ("linkedin.com",), r"^/in/[^/]+/?$"),
    ("YouTube", ("youtube.com", "youtu.be"), r"^/(?:@[\w.\-]+|channel/[^/]+|c/[^/]+|user/[^/]+)/?$"),
    ("Reddit", ("reddit.com",), r"^/(?:u|user)/[^/]+/?$"),
    ("Nextdoor", ("nextdoor.com",), r"^/profile/[^/]+/?$"),
    ("Threads", ("threads.net", "threads.com"), r"^/@[\w.\-]+/?$"),
    ("Bluesky", ("bsky.app",), r"^/profile/[^/]+/?$"),
    ("Pinterest", ("pinterest.com",), r"^/[\w]+/?$"),
)
# First path parts that are never someone's account
NOT_ACCOUNTS = {"groups", "events", "watch", "pages", "hashtag", "share", "photo.php", "story.php",
                "marketplace", "reel", "reels", "p", "explore", "stories", "tv", "search", "i", "home",
                "posts", "pulse", "status", "video", "login", "help", "about", "settings"}
MATCH_ORDER = ("own", "likely", "same name")


def _host(url):
    host = (urlsplit(url).hostname or "").lower()
    return re.sub(r"^(?:www|m|mobile|web)\.", "", host)


def _on(host, domains):
    return any(host == d or host.endswith("." + d) for d in domains)


def is_people_search(url):
    return _on(_host(url), PEOPLE_SEARCH)


def platform(url):
    host = _host(url)
    return next((name for name, domains, _ in PLATFORMS if _on(host, domains)), None)


def _fold(text):
    """Lowercase ASCII: 'Zoë O’Neill' -> "zoe o'neill"."""
    return unicodedata.normalize("NFKD", str(text or "")).encode("ascii", "ignore").decode().lower()


def _key(name):
    """'O'NEILL' -> 'oneill', 'De la Cruz' -> 'delacruz', 'Mary-Ann' -> 'maryann'."""
    return re.sub(r"[^a-z0-9]", "", _fold(name))


def _loose(key):
    """A name key that may be split by an apostrophe, hyphen or space: o'neill, o neill."""
    return r"[' .\-]{0,2}".join(map(re.escape, key))


def _name_pattern(first, last):
    """The first name, up to two middle names or initials, then the last name (a
    possessive 's allowed); or 'Last, First'. Only spaces and periods separate them, so
    'Ann Smith & Bo Lee' doesn't name Ann Lee."""
    f, l = _loose(first), _loose(last)
    return re.compile(rf"(?<![a-z0-9]){f}(?:[ .]+[a-z0-9]+){{0,2}}?[ .]+{l}(?:'?s)?(?![a-z0-9])"
                      rf"|(?<![a-z0-9]){l}[ ,]{{1,3}}{f}(?![a-z0-9])")


def _names(person):
    """[(pattern, earlier last name or None, last-name key)]: the current name first."""
    first = (person.get("first_name") or (person.get("full_name") or "").split(" ")[0]).strip()
    firsts = list(dict.fromkeys(k for k in (_key(first.split(" ")[0] if first else ""), _key(first)) if k))
    out = []
    lasts = [(person.get("last_name") or "", None)] + [(x, str(x).title()) for x in person.get("previous_last_names") or []]
    for last, earlier in lasts:
        lk = _key(last)
        if lk:
            out += [(_name_pattern(fk, lk), earlier, lk) for fk in firsts]
    return out


def _place_keys(person):
    keys = []
    city = _key(person.get("city"))
    if len(city) > 2:
        keys.append(city)
    county = _key(person.get("county"))
    if len(county) > 2:
        keys.append(county if county.endswith("county") else county + "county")
    z = str(person.get("zip") or "")[:5]
    if len(z) == 5 and z.isdigit():
        keys.append(z)
    return keys


def _placed(text, keys):
    return any(re.search(rf"(?<![a-z0-9]){_loose(k)}(?![a-z0-9])", text) for k in keys)


def _birth_year(person):
    by = str(person.get("birth_year") or "")
    if by.isdigit():
        return int(by)
    age = str(person.get("age") or "").strip()
    return time.gmtime().tm_year - int(age) if age.isdigit() else None


def page_year(date):
    """The year a result is from, when its date says: 'Jul 12, 2025', '2 years ago', '3 weeks ago'."""
    s = str(date or "").lower()
    m = re.search(r"\b(?:19|20)\d{2}\b", s)
    if m:
        return int(m.group())
    m = re.search(r"(\d+)\s+years?\s+ago", s)
    if m:
        return time.gmtime().tm_year - int(m.group(1))
    if re.search(r"\b(?:ago|yesterday|today)\b", s):
        return time.gmtime().tm_year
    return None


# An age or birth year right after the name: "Ann Lee, age 55", "Ann Lee, 55,", "Ann Lee (55)",
# "Ann Lee is 55 years old", "Ann Lee, now 55", "Ann Lee (born 1970)", "Ann Lee was born in May 1970".
AGE_AFTER_NAME = re.compile(
    r"^[\s,(]*(?:age[ds]?:?\s*(\d{1,3})\b"
    r"|(?:is\s+|now\s+)?(\d{1,3})[\s-]*(?:years?|yrs?)[\s-]*old\b"
    r"|now\s+(\d{1,3})\b(?![.,]\d))"
    r"|^\s*(?:,\s*(\d{1,3})\s*[,)]|\(\s*(\d{1,3})\s*\))")
BORN_AFTER_NAME = re.compile(r"^[\s,(]*(?:who\s+)?(?:was\s+)?(?:born|b\.)\s+(?:in\s+|on\s+)?(?:[a-z]+\.?\s+)?"
                             r"(?:\d{1,2},?\s+)?(?:of\s+)?((?:19|20)\d{2})\b")


def age_conflict(text, pattern, born, year):
    """Why the age or birth year given right after the name rules this voter out, or None.
    An undated page can be old, so a younger age there proves nothing; an older one does."""
    if not born:
        return None
    now = time.gmtime().tm_year
    for m in pattern.finditer(text):
        tail = text[m.end():m.end() + 80]
        a = AGE_AFTER_NAME.match(tail)
        age = int(next(g for g in a.groups() if g)) if a else None
        if age and 5 <= age <= 110:
            if year and abs((year - age) - born) > 2:
                return f"the page gives age {age} in {year}; the voter was born in {born}"
            if not year and age > now - born + 1:
                return f"the page gives age {age}; the voter is {now - born}"
        b = BORN_AFTER_NAME.match(tail)
        if b and abs(int(b.group(1)) - born) > 1:
            return f"the page gives a birth year of {b.group(1)}; the voter was born in {born}"
    return None


def _canonical(url):
    """One key per page: no scheme, www, trailing slash or tracking/language parameters."""
    u = urlsplit(url)
    keep = {k: v for k, v in parse_qs(u.query).items() if k in ("v", "id", "story_fbid", "fbid")}
    query = "&".join(f"{k}={v[0]}" for k, v in sorted(keep.items()))
    return f"{_host(url)}{u.path.rstrip('/')}" + (f"?{query}" if query else "")


def _account(url, plat):
    """'@handle' (or the profile path) when the address is a person's own account on `plat`."""
    path = urlsplit(url).path
    shape = next(s for name, _, s in PLATFORMS if name == plat)
    parts = [x for x in path.split("/") if x]
    if not parts or parts[0].lower() in NOT_ACCOUNTS or not re.match(shape, path):
        return None
    if plat in ("Instagram", "X / Twitter", "TikTok", "Threads"):
        return "@" + parts[-1].lstrip("@")
    if plat == "Reddit":
        return "u/" + parts[-1]
    if plat == "Facebook" and parts[0].lower() == "people":
        return parts[1]
    return parts[-1]


def _official_handles(profile):
    facts = (((profile.get("records") or {}).get("entity") or {}).get("facts") or {})
    out = []
    for key in ("twitter", "facebook", "instagram", "linkedin", "youtube_channel", "tiktok", "official_website"):
        for v in facts.get(key, []):
            h = re.sub(r"^https?://", "", str(v).lower()).strip("/")
            if len(h) > 3:
                out.append(h)
    return out


def _namesakes(person, household):
    """{last-name key: 'Ann Lee (54)'} for each co-resident with the voter's first name."""
    first = _key((person.get("first_name") or "").split(" ")[0])
    out = {}
    for c in (household or {}).get("co_residents") or []:
        parts = str(c.get("name") or "").split()
        if first and parts and _key(parts[0]) == first and c.get("surname_display"):
            who = f"{c['name']} ({c['age']})" if c.get("age") else c["name"]
            out.setdefault(_key(c["surname_display"]), []).append(who)
    return out


def searched_platforms(queries):
    """Which platforms the searches covered, from their site: filters."""
    text = " ".join(q or "" for q in queries)
    return [name for name, domains, _ in PLATFORMS
            if any(re.search(rf"site:(?:www\.)?{re.escape(d)}", text) for d in domains)]


def _voter(profile):
    """What judging a page against this voter needs, worked out once."""
    person = profile.get("person") or {}
    return {"names": _names(person), "place": _place_keys(person), "born": _birth_year(person),
            "namesakes": _namesakes(person, profile.get("household")), "handles": _official_handles(profile),
            "current": _key(person.get("last_name"))}


def judge(voter, r):
    """(why it was left out, None) or (None, hit) for one search result."""
    url = r["url"]
    if is_people_search(url):
        return "people_search", None
    title, snippet = str(r.get("title") or ""), str(r.get("snippet") or "")
    slug = re.sub(r"[-_/+]+", " ", unquote(urlsplit(url).path))  # /ann-lee-123 -> ann lee 123
    text = _fold(f"{title} \n {snippet} \n {slug}")
    matched = next(((p, earlier, lk) for p, earlier, lk in voter["names"] if p.search(text)), None)
    if voter["names"] and not matched:
        return "other_people", None
    pattern, earlier, last_key = matched or (None, None, "")
    date = r.get("date") or r.get("published")
    if pattern and age_conflict(_fold(f"{title} \n {snippet}"), pattern, voter["born"], page_year(date)):
        return "age_does_not_fit", None
    match = ("own" if any(h in url.lower() for h in voter["handles"])
             else "likely" if _placed(text, voter["place"]) else "same name")
    hit = {"title": title or url, "url": url, "snippet": snippet, "date": date, "match": match}
    if r.get("source"):
        hit["source"] = r["source"]
    if earlier:
        hit["as"] = earlier
    plat = platform(url)
    if plat:
        hit["platform"] = plat
        handle = _account(url, plat)
        hit["kind"] = "profile" if handle and pattern and pattern.search(_fold(title)) else "mention"
        if hit["kind"] == "profile":
            hit["handle"] = handle
    # A co-resident has this name too (a parent, say) -- unless the page also gives the
    # voter's current last name, as a wedding page under the maiden name does.
    # Their place can't tell them apart, so such a page is never more than "same name".
    also_current = earlier and voter["current"] and _placed(text, [voter["current"]])
    if voter["namesakes"].get(last_key) and not also_current:
        hit["warning"] = (f"{' and '.join(voter['namesakes'][last_key])} also lives at this address and "
                          "has this name, so this page may be about them")
        if match == "likely":
            hit["match"] = "same name"
    return None, hit


def names_them(profile, results):
    """How many results are about this voter (the fallback searches run when none are)."""
    voter = _voter(profile)
    return sum(1 for r in results or [] if isinstance(r, dict) and r.get("url") and judge(voter, r)[1])


def organize(plan, raw, profile):
    """plan: [(label, {"engine", "q", ...})]; raw: {label: {"results": [...]} or {"error": ...}}.
    Returns the dossier's web section (see the module docstring)."""
    voter = _voter(profile)
    queries = {label: (spec or {}).get("q") for label, spec in plan or []}
    engines = {label: (spec or {}).get("engine") for label, spec in plan or []}
    hits, searches = {}, []
    removed = {"people_search": set(), "other_people": set(), "age_does_not_fit": set()}
    for label, res in (raw or {}).items():
        res = res if isinstance(res, dict) else {}
        found = [r for r in res.get("results") or [] if isinstance(r, dict) and r.get("url")]
        kept = 0
        for r in found:
            key = _canonical(r["url"])
            why, hit = judge(voter, r)
            if why:
                removed[why].add(key)
                continue
            kept += 1
            if key in hits:
                hits[key]["found_by"].append(label)
                continue
            hit["found_by"] = [label]
            hit["engine"] = engines.get(label) or ("google_news" if label.startswith("news") else "google")
            hits[key] = hit
        entry = {"search": label, "query": res.get("query") or queries.get(label), "results": len(found),
                 "kept": kept}
        for extra in ("fallback", "error", "note"):
            if res.get(extra) and not (extra == "error" and "hasn't returned any results" in str(res[extra])):
                entry[extra] = res[extra]  # (an empty page, in profiles saved before serpapi said so)
        searches.append(entry)

    removed["other_people"] -= set(hits)  # another search's snippet did name them
    rank = {m: i for i, m in enumerate(MATCH_ORDER)}
    ordered = sorted(hits.values(), key=lambda h: ("warning" in h, rank[h["match"]], h.get("kind") != "profile"))
    social = {}
    for name, _, _ in PLATFORMS:
        on = [h for h in ordered if h.get("platform") == name]
        if on:
            social[name] = on
    news = [h for h in ordered if not h.get("platform") and h["engine"] == "google_news"]
    pages = [h for h in ordered if not h.get("platform") and h["engine"] != "google_news"]
    for h in ordered:
        h.pop("engine", None)
        h.pop("platform", None)
    return {"social": social, "social_searched": searched_platforms(queries.values()), "news": news,
            "pages": pages, "removed": {k: len(v) for k, v in removed.items()}, "searches": searches}


def section(profile):
    """The web section of a profile, organizing one saved before this module existed."""
    web = profile.get("web") or {}
    if "searches" in web:
        return web
    return organize([], web, profile)


def all_hits(web):
    """Every kept hit: social (each platform), news, then other pages."""
    return [h for hs in (web.get("social") or {}).values() for h in hs] + list(web.get("news") or []) \
        + list(web.get("pages") or [])
