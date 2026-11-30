"""Tavily API client -- search with extracted page content.

Why this matters for name matching: SerpApi gives titles and 1-2 line snippets.
Tavily returns the page content, which is what you need to (a) prove the person is
actually named on the page and (b) find partisan language buried in the body.

Docs: https://docs.tavily.com/documentation/api-reference/endpoint/search
Key: env TAVILY_API_KEY (or .env)
"""
import json
import os
import time
import urllib.error
import urllib.request

BASE = "https://api.tavily.com"
CACHE_DIR = os.path.join(os.environ.get("VOTER_PROFILER_CACHE") or os.path.join(os.path.dirname(os.path.abspath(__file__)), ".cache"), "tavily")


def _key():
    k = os.environ.get("TAVILY_API_KEY")
    if k:
        return k
    env = os.path.join(os.path.dirname(os.path.abspath(__file__)), ".env")
    if os.path.exists(env):
        for line in open(env, encoding="utf-8"):
            if line.startswith("TAVILY_API_KEY="):
                return line.split("=", 1)[1].strip().strip('"')
    return None


def available():
    return bool(_key())


def _cache_path(payload):
    import hashlib
    h = hashlib.sha256(json.dumps(payload, sort_keys=True).encode()).hexdigest()[:20]
    return os.path.join(CACHE_DIR, f"t-{h}.json")


def search(query, max_results=8, depth="advanced", include_domains=None,
           exclude_domains=None, days=None, cache=True):
    """POST /search. Returns {results: [...], answer, error}."""
    key = _key()
    if not key:
        return {"error": "TAVILY_API_KEY not set", "results": []}

    payload = {"query": query, "max_results": max_results,
               "search_depth": depth, "include_answer": False}
    if include_domains:
        payload["include_domains"] = include_domains
    if exclude_domains:
        payload["exclude_domains"] = exclude_domains
    if days:
        payload["days"] = days

    cp = _cache_path(payload)
    if cache and os.path.exists(cp):
        try:
            return json.load(open(cp, encoding="utf-8"))
        except Exception:
            pass

    body = json.dumps(payload).encode()
    req = urllib.request.Request(
        BASE + "/search", data=body,
        headers={"Content-Type": "application/json",
                 "Authorization": f"Bearer {key}",
                 "User-Agent": "voter-profiler/0.4"},
    )
    for attempt in range(3):
        try:
            with urllib.request.urlopen(req, timeout=45) as resp:
                data = json.load(resp)
            break
        except urllib.error.HTTPError as e:
            if e.code in (429, 500, 502, 503):
                time.sleep(3 * (attempt + 1))
                continue
            return {"error": f"HTTP {e.code}: {e.read()[:200].decode('utf-8', 'replace')}",
                    "results": []}
        except Exception as e:
            return {"error": str(e), "results": []}
    else:
        return {"error": "retries exhausted", "results": []}

    out = []
    for r in data.get("results", []):
        out.append({
            "title": (r.get("title") or "").strip(),
            "url": r.get("url"),
            "content": (r.get("content") or ""),
            "score": r.get("score"),
        })
    res = {"results": out, "response_time": data.get("response_time")}
    os.makedirs(CACHE_DIR, exist_ok=True)
    json.dump(res, open(cp, "w", encoding="utf-8"))
    return res


def usage():
    """GET /usage -- plan, used, limit. Free 'Researcher' tier is 1000 credits/month."""
    key = _key()
    if not key:
        return {"error": "TAVILY_API_KEY not set"}
    try:
        req = urllib.request.Request(f"{BASE}/usage",
                                     headers={"Authorization": f"Bearer {key}"})
        with urllib.request.urlopen(req, timeout=20) as r:
            d = json.load(r)
        acct = d.get("account", {})
        return {"plan": acct.get("current_plan"), "used": acct.get("plan_usage"),
                "limit": acct.get("plan_limit")}
    except Exception as e:
        return {"error": str(e)}


def verify_person(first, last, role_hint="", city="Milwaukee"):
    """Search specifically for evidence that ties this name to this government body."""
    kws = " ".join(role_hint.split()[:3])
    q = f'"{first} {last}" {city} County {kws}'.strip()
    return search(q, max_results=8, depth="advanced")