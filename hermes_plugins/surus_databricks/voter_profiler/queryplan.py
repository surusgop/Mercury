"""The web searches run for each voter.

Every voter gets the same profile: identity on the open web, news, and social
media. `depth` sets how many searches that takes (each SerpApi query is one
credit):

  quick     identity, news, one combined social-media search          ~3
  standard  quick + LinkedIn on its own                               ~4
  deep      identity (2 pages), news, each platform on its own, video ~12

Every query carries the voter's city (or "<county> County" when the city is
unknown), so a common name doesn't return every namesake in the country. Extra terms (e.g. "obituary", "church") add one
search each. A voter with an earlier last name in the voter file (a maiden
name, say) is also searched under it: web and social media, plus news at deep
depth (2 or 3 more searches per earlier name).
"""

PLATFORMS = {
    "linkedin": 'site:linkedin.com/in "{name}" {city}',
    "facebook": 'site:facebook.com "{name}" {city}',
    "instagram": 'site:instagram.com "{name}" {city}',
    "x_twitter": '(site:x.com OR site:twitter.com) "{name}" {city}',
    "tiktok": 'site:tiktok.com "{name}" {city}',
    "reddit": 'site:reddit.com "{name}" {city}',
    "youtube": 'site:youtube.com "{name}" {city}',
    "nextdoor": 'site:nextdoor.com "{name}" {city}',
}

# One search across the main platforms (quick and standard depth).
SOCIAL = ('"{name}" {city} (site:facebook.com OR site:instagram.com OR site:x.com OR site:twitter.com '
          'OR site:tiktok.com OR site:nextdoor.com)')

DEPTHS = ("quick", "standard", "deep")
MAX_EXTRA_TERMS = 5
MAX_PREVIOUS = 2   # earlier last names searched per voter


def profile_plan(person, extra_terms=None, depth="standard"):
    depth = depth if depth in DEPTHS else "standard"
    name = person["full_name"]
    city = (person.get("city") or "").strip()
    county = (person.get("county") or "").strip()
    if not city and county:  # no city: the county still tells namesakes apart
        city = county if county.lower().endswith("county") else f"{county} County"
    state = (person.get("state") or "").strip()
    base = " ".join(x for x in (f'"{name}"', f'"{city}"' if city else "", state) if x)
    plan = [
        ("identity", {"engine": "google", "q": base, "pages": 2 if depth == "deep" else 1}),
        ("news", {"engine": "google_news", "q": " ".join(x for x in (f'"{name}"', city or state) if x)}),
    ]
    if depth == "deep":
        for label, tpl in PLATFORMS.items():
            plan.append((f"platform_{label}", {"engine": "google",
                                               "q": tpl.format(name=name, city=city or state).strip()}))
        plan.append(("video", {"engine": "youtube", "q": " ".join(x for x in (f'"{name}"', city) if x)}))
    else:
        plan.append(("platform_social", {"engine": "google", "q": SOCIAL.format(name=name, city=city or state)}))
        if depth == "standard":
            plan.append(("platform_linkedin", {"engine": "google",
                                               "q": PLATFORMS["linkedin"].format(name=name, city=city or state)}))
    first = (person.get("first_name") or name.split(" ")[0]).strip()
    for prev in [str(p).strip() for p in (person.get("previous_last_names") or []) if str(p).strip()][:MAX_PREVIOUS]:
        alt = f"{first} {prev}"
        plan.append((f"identity_prev_{prev}", {"engine": "google", "q": " ".join(
            x for x in (f'"{alt}"', f'"{city}"' if city else "", state) if x)}))
        if depth == "deep":
            plan.append((f"news_prev_{prev}", {"engine": "google_news",
                                               "q": " ".join(x for x in (f'"{alt}"', city or state) if x)}))
        plan.append((f"platform_social_prev_{prev}", {"engine": "google",
                                                      "q": SOCIAL.format(name=alt, city=city or state)}))
    for t in [str(t).strip() for t in (extra_terms or []) if str(t).strip()][:MAX_EXTRA_TERMS]:
        plan.append((f"term_{t}", {"engine": "google", "q": f"{base} {t}"}))
    return plan


def previous_name_cost(depth="standard"):
    """Extra searches for each earlier last name a voter has (see previous_names.py)."""
    return 3 if depth == "deep" else 2


def per_person_cost(depth="standard", extra_terms=None):
    """Searches one voter costs at this depth (before cache hits)."""
    return estimate_cost(profile_plan({"full_name": "x", "city": "y", "state": "z"}, extra_terms, depth))


def estimate_cost(plan):
    """Rough SerpApi credit estimate: google pages cost one call per page."""
    n = 0
    for _, p in plan:
        if p["engine"] == "google":
            n += p.get("pages", 1)
        else:
            n += 1
    return n
