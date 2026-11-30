"""GDELT DOC 2.1 API -- deep news/web footprint (free, no key).

Modes implemented:
  artlist            article list for one or more query variants
  timelinevol        article-volume time series
  timelinetone       average tone series
  timelinetonechart  tone bucket distribution

Docs: https://blog.gdeltproject.org/gdelt-doc-2-0-api-debuts/
"""
import hashlib
import json
import os
import re
import time
import urllib.error
import urllib.parse
import urllib.request
from collections import Counter

BASE = "https://api.gdeltproject.org/api/v2/doc/doc"
UA = {"User-Agent": "voter-profiler/0.3 (+research)"}
MIN_INTERVAL = 6.0   # GDELT throttles by IP; keep >=6s between calls globally
CACHE_DIR = os.path.join(os.environ.get("VOTER_PROFILER_CACHE") or os.path.join(os.path.dirname(os.path.abspath(__file__)), ".cache"), "gdelt")
_last_call = [0.0]


def _throttle():
    wait = MIN_INTERVAL - (time.time() - _last_call[0])
    if wait > 0:
        time.sleep(wait)
    _last_call[0] = time.time()


def _get(params, timeout=45, retries=3):
    url = BASE + "?" + urllib.parse.urlencode(params)
    cp = os.path.join(CACHE_DIR, hashlib.sha256(url.encode()).hexdigest()[:24] + ".json")
    if os.path.exists(cp):
        try:
            return json.load(open(cp, encoding="utf-8"))
        except Exception:
            pass
    last = None
    for attempt in range(retries):
        _throttle()
        try:
            req = urllib.request.Request(url, headers=UA)
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                raw = resp.read().decode("utf-8", "replace")
            break
        except urllib.error.HTTPError as e:
            last = e
            if e.code == 429:
                time.sleep(20 * (attempt + 1))   # GDELT throttles hard; back off
                continue
            raise
        except Exception as e:
            last = e
            time.sleep(3 * (attempt + 1))
    else:
        raise last
    # GDELT returns HTTP 200 with an HTML error page on bad queries
    if raw.lstrip().startswith("<"):
        m = re.search(r"<title>(.*?)</title>", raw, re.S)
        raise RuntimeError(f"GDELT error page: {(m.group(1).strip() if m else raw[:200])}")
    try:
        return json.loads(raw)
    finally:
        os.makedirs(CACHE_DIR, exist_ok=True)
        with open(cp, "w", encoding="utf-8") as f:
            f.write(raw)


def _clean_domain(url_or_domain):
    d = (url_or_domain or "").replace("https://", "").replace("http://", "")
    return d.split("/")[0].lower()


def query_variants(full_name, city=None, state=None, alt_names=None, max_variants=4):
    """Ordered, increasingly loose query variants for disambiguation.

    `alt_names` are orthographic variants of the same name (apostrophes, middle
    initials, nicknames) -- they raise recall without introducing new people.
    """
    names = [full_name]
    for n in (alt_names or []):
        if n.lower() != full_name.lower() and n.lower() not in {x.lower() for x in names}:
            names.append(n)
    names = names[:2]   # cap: GDELT throttles, so don't multiply queries

    q = []
    for n in names:
        if city:
            q.append(f'"{n}" "{city}"')
        q.append(f'"{n}"')
    if state:
        q.append(f'"{full_name}" "{state}"')

    seen, out = set(), []
    for x in q:
        if x not in seen:
            seen.add(x)
            out.append(x)
    return out[:max_variants]


def articles(full_name, city=None, state=None, max_records=250, timespan=None,
             alt_names=None):
    """Deduplicated article list across query variants, with footprint stats."""
    seen, arts, per_query = {}, [], {}
    for q in query_variants(full_name, city, state, alt_names=alt_names):
        params = {"query": q, "mode": "artlist", "maxrecords": max_records,
                  "format": "json", "sourcelang": "english"}
        if timespan:
            params["timespan"] = timespan
        try:
            data = _get(params)
        except Exception as e:
            per_query[q] = {"error": str(e)}
            continue
        items = data.get("articles", [])
        per_query[q] = len(items)
        for a in items:
            url = a.get("url")
            if not url or url in seen:
                continue
            seen[url] = True
            arts.append({
                "title": (a.get("title") or "").strip(),
                "url": url,
                "domain": _clean_domain(a.get("domain") or url),
                "country": a.get("sourcecountry"),
                "language": a.get("language"),
                "seendate": a.get("seendate"),
                "socialimage": a.get("socialimage"),
            })
        if len(arts) >= max_records * 1.5:
            break

    stats = {
        "count": len(arts),
        "unique_domains": len({a["domain"] for a in arts}),
        "top_domains": Counter(a["domain"] for a in arts).most_common(15),
        "countries": Counter(a["country"] for a in arts if a["country"]).most_common(10),
        "per_query": per_query,
        "date_range": _date_range(arts),
    }
    return {"articles": arts, "stats": stats}


def _date_range(arts):
    ds = sorted(a["seendate"] for a in arts if a.get("seendate"))
    if not ds:
        return None
    return {"earliest": ds[0], "latest": ds[-1]}


def timeline(full_name, city=None, mode="timelinevol", timespan="5y"):
    """Timeline series. mode: timelinevol | timelinetone | timelinetonechart."""
    q = f'"{full_name}"'
    if city:
        q = f'{q} "{city}"'
    params = {"query": q, "mode": mode, "format": "json", "timespan": timespan}
    try:
        data = _get(params)
    except Exception as e:
        return {"error": str(e), "series": []}
    series = []
    for block in data.get("timeline", []):
        series.append({
            "series": block.get("series"),
            "points": [{"date": p.get("date"), "value": p.get("value", p.get("norm"))}
                       for p in block.get("data", [])],
        })
    return {"series": series, "mode": mode, "timespan": timespan}


def tone_distribution(full_name, city=None, timespan="5y"):
    """Bucket average tone over time into positive/neutral/negative slices."""
    tl = timeline(full_name, city, mode="timelinetone", timespan=timespan)
    if tl.get("error") or not tl["series"]:
        return {"error": tl.get("error", "no data"), "buckets": {}}
    pts = [p for block in tl["series"] for p in block["points"] if p["value"] is not None]
    vals = [float(p["value"]) for p in pts]
    buckets = {
        "very_negative": sum(1 for v in vals if v <= -5),
        "negative": sum(1 for v in vals if -5 < v <= -1),
        "neutral": sum(1 for v in vals if -1 < v < 1),
        "positive": sum(1 for v in vals if 1 <= v < 5),
        "very_positive": sum(1 for v in vals if v >= 5),
    }
    avg = round(sum(vals) / len(vals), 2) if vals else None
    return {"buckets": buckets, "average_tone": avg, "samples": len(vals)}


STOPWORDS = set("""a an the and or of to in for on with at by from as is are was were be been
has have had this that his her their its it they he she you we i not but if then than into
about after before over under more most other some such no nor only own same so too very can
will just don should now new says said say one two three also amid via report reports""".split())


def co_occurring(articles_list, limit=20):
    """Rank entities/topics that co-occur with the subject in headlines."""
    words = Counter()
    for a in articles_list:
        for w in re.findall(r"[A-Za-z][A-Za-z'\-]{3,}", a["title"]):
            lw = w.lower()
            if lw in STOPWORDS:
                continue
            words[lw] += 1
    return [{"term": w, "count": c} for w, c in words.most_common(limit) if c > 1]


def ascii_sparkline(points, width=48):
    if not points:
        return ""
    vals = [float(p["value"] or 0) for p in points]
    if len(vals) > width:
        step = len(vals) / width
        vals = [max(vals[int(i * step):int((i + 1) * step)] or [0]) for i in range(width)]
    hi = max(vals) or 1
    chars = " ▁▂▃▄▅▆▇█"
    return "".join(chars[min(8, int(v / hi * 8))] for v in vals)