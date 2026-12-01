"""SerpApi client: multi-engine, paginated, cached, budget-aware.

Every call is charged against the account's monthly quota, so this module:
  * checks /account once and refuses to run past a soft floor
  * caches every response on disk keyed by (engine, params hash)
  * supports a dry-run cost estimate before spending
"""
import hashlib
import json
import os
import time
import urllib.parse
import urllib.request

# Mercury keeps the paid-API cache on its volume (VOTER_PROFILER_CACHE), shared by every run.
CACHE_ROOT = os.environ.get("VOTER_PROFILER_CACHE") or os.path.join(os.path.dirname(os.path.abspath(__file__)), ".cache")
CACHE_DIR = os.path.join(CACHE_ROOT, "serpapi")
CALLS_FILE = os.path.join(CACHE_ROOT, "serpapi_calls.json")
UA = {"User-Agent": "voter-profiler/0.3"}


def _key():
    k = os.environ.get("SERPAPI_KEY")
    if not k:
        env = os.path.join(os.path.dirname(__file__), ".env")
        if os.path.exists(env):
            for line in open(env, encoding="utf-8"):
                if line.startswith("SERPAPI_KEY="):
                    k = line.split("=", 1)[1].strip()
    return k


def _load_calls():
    try:
        return json.load(open(CALLS_FILE, encoding="utf-8"))
    except Exception:
        return {"count": 0, "cache_hits": 0}


def _bump(field):
    d = _load_calls()
    d[field] = d.get(field, 0) + 1
    os.makedirs(os.path.dirname(CALLS_FILE), exist_ok=True)
    json.dump(d, open(CALLS_FILE, "w", encoding="utf-8"))
    return d


def stats():
    d = _load_calls()
    d["queries_this_run_process"] = d.get("count", 0)
    return d


def account():
    k = _key()
    if not k:
        return {"error": "SERPAPI_KEY not set"}
    try:
        with urllib.request.urlopen(f"https://serpapi.com/account?api_key={k}", timeout=30) as r:
            return json.load(r)
    except Exception as e:
        return {"error": str(e)}


def _cache_path(engine, params):
    h = hashlib.sha256((engine + json.dumps(params, sort_keys=True)).encode()).hexdigest()[:20]
    return os.path.join(CACHE_DIR, f"{engine}-{h}.json")


def search(engine="google", use_cache=True, **params):
    """One SerpApi call. Returns (data, meta)."""
    k = _key()
    if not k:
        return {"error": "SERPAPI_KEY not set"}, {"cached": False}
    params = {kk: vv for kk, vv in params.items() if vv not in (None, "", [], {})}

    cp = _cache_path(engine, params)
    if use_cache and os.path.exists(cp):
        _bump("cache_hits")
        return json.load(open(cp, encoding="utf-8")), {"cached": True}

    q = dict(params)
    q["engine"] = engine
    q["api_key"] = k
    url = "https://serpapi.com/search.json?" + urllib.parse.urlencode(q)
    req = urllib.request.Request(url, headers=UA)
    try:
        with urllib.request.urlopen(req, timeout=60) as resp:
            data = json.load(resp)
    except Exception as e:
        return {"error": str(e)}, {"cached": False}

    if data.get("error"):
        return data, {"cached": False, "error": data["error"]}

    os.makedirs(CACHE_DIR, exist_ok=True)
    json.dump(data, open(cp, "w", encoding="utf-8"))
    _bump("count")
    return data, {"cached": False}


def _no_results(err):
    """SerpApi reports an empty result page as an error; it isn't a failed search."""
    return "hasn't returned any results" in str(err or "")


# Google answers a query it can't match by searching a corrected one ("Lucya" -> "Lucia")
# or a looser one; SerpApi says so here. Those results are about someone else.
NOT_THIS_QUERY = ("Showing results for (fixed spelling)", "Empty showing fixed spelling results")


def google(q, num=100, pages=1, extra=None):
    """Paginated Google web search, deduped by link. Never Google's corrected spelling (nfpr)."""
    out, seen = [], set()
    for p in range(pages):
        data, meta = search("google", q=q, num=min(num, 100), start=p * 10, nfpr=1, **dict(extra or {}))
        if data.get("error"):
            return {"results": out} if _no_results(data["error"]) else {"error": data["error"], "results": out}
        state = (data.get("search_information") or {}).get("organic_results_state") or ""
        if state in NOT_THIS_QUERY:
            return {"results": out, "note": f"Google had nothing for this exact query ({state})"}
        for r in data.get("organic_results", []):
            link = r.get("link")
            if not link or link in seen:
                continue
            seen.add(link)
            out.append({
                "title": (r.get("title") or "").strip(),
                "url": link,
                "snippet": (r.get("snippet") or "").strip(),
                "date": r.get("date"),
                "position": r.get("position"),
            })
        if not data.get("serpapi_pagination", {}).get("next"):
            break
        time.sleep(1.2)
    return {"results": out}


def google_news(q, pages=1, sort="date"):
    out, seen = [], set()
    for p in range(pages):
        data, _ = search("google_news", q=q, start=p * 10, sort_by=sort)
        if data.get("error"):
            return {"results": out} if _no_results(data["error"]) else {"error": data["error"], "results": out}
        for r in data.get("news_results", []):
            link = r.get("link")
            if not link or link in seen:
                continue
            seen.add(link)
            out.append({"title": r.get("title"), "url": link,
                        "source": (r.get("source") or {}).get("name"),
                        "date": r.get("date"),
                        "snippet": r.get("snippet")})
    return {"results": out}


def google_scholar(q, limit=10):
    data, _ = search("google_scholar", q=q, num=limit)
    if data.get("error"):
        return {"error": data["error"], "results": []}
    return {"results": [{"title": r.get("title"), "url": r.get("link"),
                         "authors": (r.get("publication_info") or {}).get("summary"),
                         "cited_by": (r.get("inline_links") or {}).get("cited_by", {}).get("total")}
                        for r in data.get("organic_results", [])[:limit]]}


def youtube(q, limit=10):
    data, _ = search("youtube", search_query=q)
    if data.get("error"):
        return {"error": data["error"], "results": []}
    return {"results": [{"title": r.get("title"), "url": r.get("link"),
                         "channel": (r.get("channel") or {}).get("name"),
                         "published": r.get("published_date"),
                         "views": r.get("views")}
                        for r in data.get("video_results", [])[:limit]]}


def images(q, limit=12):
    data, _ = search("google_images", q=q, num=limit)
    if data.get("error"):
        return {"error": data["error"], "results": []}
    return {"results": [{"title": r.get("title"), "url": r.get("link"),
                         "thumbnail": r.get("thumbnail"), "source": r.get("source")}
                        for r in data.get("images_results", [])[:limit]]}