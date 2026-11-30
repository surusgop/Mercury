"""Query plans per research mode.

private  -- defensible layer for people who have NOT entered public life:
            general web search with strong disambiguation, no platform
            targeting, no records fishing. Costs ~4-6 SerpApi searches.
public   -- public figures only: identity, platform footprint, professional,
            press, scholarship, video, images. Costs ~12-18 searches.
"""

PLATFORMS = {
    "linkedin": 'site:linkedin.com/in "{name}"',
    "facebook": 'site:facebook.com "{name}"',
    "instagram": 'site:instagram.com "{name}"',
    "x_twitter": '(site:x.com OR site:twitter.com) "{name}"',
    "tiktok": 'site:tiktok.com "{name}"',
    "github": 'site:github.com "{name}"',
    "reddit": 'site:reddit.com "{name}"',
    "youtube": 'site:youtube.com "{name}"',
}


PLATFORM_TERMS = {"linkedin", "facebook", "instagram", "twitter", "x.com", "tiktok",
                  "github", "reddit", "youtube", "social", "profile", "handle"}


def private_plan(person, extra_terms=None):
    """Disambiguated general web search -- identity confirmation only.

    Platform targeting is excluded by construction: private mode does not
    resolve social accounts, so platform-ish extra terms are filtered out
    rather than quietly turning into a profile sweep.
    """
    base = f'"{person["full_name"]}" "{person["city"]}" {person["state"]}'.strip()
    plan = [
        ("identity", {"engine": "google", "q": base, "pages": 1}),
        ("identity_loose", {"engine": "google",
                            "q": f'"{person["full_name"]}" {person["state"]}', "pages": 1}),
    ]
    safe_terms = [t for t in (extra_terms or [])
                  if t.lower().strip() not in PLATFORM_TERMS and "site:" not in t.lower()]
    for t in safe_terms[:2]:
        plan.append((f"term_{t}", {"engine": "google", "q": f'{base} {t}', "pages": 1}))
    return plan


def public_plan(person, extra_terms=None):
    name = person["full_name"]
    city_state = f'{person["city"]} {person["state"]}'.strip()
    base = f'"{name}" {city_state}'.strip()
    plan = [
        ("identity", {"engine": "google", "q": base, "pages": 2}),
        ("news", {"engine": "google_news", "q": f'"{name}"', "pages": 1}),
        ("scholar", {"engine": "google_scholar", "q": f'"{name}"'}),
        ("video", {"engine": "youtube", "q": f'"{name}"'}),
        ("images", {"engine": "google_images", "q": f'"{name}" {city_state}'.strip()}),
    ]
    for label, tpl in PLATFORMS.items():
        plan.append((f"platform_{label}", {"engine": "google", "q": tpl.format(name=name), "pages": 1}))
    for t in (extra_terms or []):
        plan.append((f"term_{t}", {"engine": "google", "q": f'{base} {t}', "pages": 1}))
    return plan


def estimate_cost(plan):
    """Rough SerpApi credit estimate: google pages cost one call per page."""
    n = 0
    for _, p in plan:
        if p["engine"] == "google":
            n += p.get("pages", 1)
        else:
            n += 1
    return n