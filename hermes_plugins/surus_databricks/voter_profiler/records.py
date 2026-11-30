"""Structured public-figure records: Wikidata + Wikipedia.

Wikidata is self-published structured data (party affiliation, offices held,
official social handles, birth date/place) -- the cleanest legitimate source
for public figures, and it carries verified handles rather than guesses.
"""
import json
import urllib.parse
import urllib.request

UA = {"User-Agent": "voter-profiler/0.3 (research)"}

WIKIDATA_API = "https://www.wikidata.org/w/api.php"
WIKI_SUMMARY = "https://en.wikipedia.org/api/rest_v1/page/summary/"

# Property ids we care about
PROPS = {
    "P569": "date_of_birth",
    "P19": "place_of_birth",
    "P102": "member_of_political_party",
    "P39": "position_held",
    "P108": "employer",
    "P69": "educated_at",
    "P734": "family_name",
    "P2002": "twitter",
    "P2013": "facebook",
    "P2003": "instagram",
    "P2397": "youtube_channel",
    "P6634": "linkedin",
    "P2001": "tiktok",
    "P856": "official_website",
}


def _get(url):
    req = urllib.request.Request(url, headers=UA)
    with urllib.request.urlopen(req, timeout=30) as r:
        return json.load(r)


def wikidata_lookup(name, hint=None):
    """Find the best-matching Wikidata entity for a person name."""
    params = {"action": "wbsearchentities", "search": name, "language": "en",
              "format": "json", "limit": 10, "type": "item"}
    try:
        data = _get(WIKIDATA_API + "?" + urllib.parse.urlencode(params))
    except Exception as e:
        return {"error": str(e)}

    candidates = []
    for r in data.get("search", []):
        desc = (r.get("description") or "").lower()
        candidates.append({"id": r["id"], "label": r.get("label"),
                           "description": r.get("description"),
                           "person_like": any(k in desc for k in
                                              ("politician", "politician", "born", "actor",
                                               "journalist", "business", "lawyer", "author",
                                               "official", "representative", "senator"))})
    candidates.sort(key=lambda c: not c["person_like"])
    if not candidates:
        return {"error": "no wikidata match", "candidates": []}
    best = candidates[0]
    return {"entity_id": best["id"], "label": best["label"],
            "description": best["description"], "candidates": candidates[:5]}


def entity_details(qid):
    params = {"action": "wbgetentities", "ids": qid, "format": "json",
              "props": "claims|labels|descriptions|sitelinks"}
    try:
        data = _get(WIKIDATA_API + "?" + urllib.parse.urlencode(params))
    except Exception as e:
        return {"error": str(e)}
    ent = (data.get("entities") or {}).get(qid, {})
    claims = ent.get("claims", {})

    out = {}
    for pid, label in PROPS.items():
        vals = []
        for c in claims.get(pid, []):
            dv = (((c.get("mainsnak") or {}).get("datavalue") or {}).get("value"))
            if dv is None:
                continue
            if isinstance(dv, dict):
                if "id" in dv:          # entity reference -> resolve later
                    vals.append({"entity": dv["id"]})
                elif "time" in dv:
                    vals.append(dv["time"].lstrip("+")[:10])
                elif "text" in dv:
                    vals.append(dv["text"])
                elif "amount" in dv:
                    vals.append(dv["amount"])
            else:
                vals.append(dv)
        if vals:
            out[label] = vals[:8]

    sitelinks = ent.get("sitelinks", {})
    return {
        "qid": qid,
        "label": (ent.get("labels", {}).get("en") or {}).get("value"),
        "description": (ent.get("descriptions", {}).get("en") or {}).get("value"),
        "facts": out,
        "wikipedia": (sitelinks.get("enwiki") or {}).get("title"),
        "website": (sitelinks.get("enwiki") or {}).get("url"),
    }


def resolve_labels(ids):
    """Resolve a batch of Q-ids to labels."""
    if not ids:
        return {}
    params = {"action": "wbgetentities", "ids": "|".join(ids[:50]),
              "format": "json", "props": "labels", "languages": "en"}
    try:
        data = _get(WIKIDATA_API + "?" + urllib.parse.urlencode(params))
        return {k: (v.get("labels", {}).get("en") or {}).get("value")
                for k, v in (data.get("entities") or {}).items()}
    except Exception:
        return {}


def wikipedia_summary(title):
    try:
        d = _get(WIKI_SUMMARY + urllib.parse.quote(title.replace(" ", "_")))
        return {"title": d.get("title"), "extract": d.get("extract"),
                "url": (d.get("content_urls", {}).get("desktop") or {}).get("page"),
                "thumbnail": (d.get("thumbnail") or {}).get("source")}
    except Exception as e:
        return {"error": str(e)}


def public_figure_profile(name):
    """Wikidata match + resolved facts + Wikipedia lede."""
    match = wikidata_lookup(name)
    if match.get("error"):
        return {"status": "no_match", "detail": match}
    det = entity_details(match["entity_id"])

    # Resolve entity refs in facts to labels
    ids = []
    for vals in det.get("facts", {}).values():
        for v in vals:
            if isinstance(v, dict) and "entity" in v:
                ids.append(v["entity"])
    labels = resolve_labels(list(dict.fromkeys(ids)))
    for key, vals in det.get("facts", {}).items():
        det["facts"][key] = [labels.get(v["entity"], v["entity"]) if isinstance(v, dict) and "entity" in v else v
                             for v in vals]

    wiki = wikipedia_summary(det["wikipedia"]) if det.get("wikipedia") else {}
    return {"status": "matched", "match": match, "entity": det, "wikipedia": wiki}