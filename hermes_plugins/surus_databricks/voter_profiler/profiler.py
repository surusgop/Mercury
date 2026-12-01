"""voter-profiler -- profile voters from the voter file and public sources.

Every record gets the same profile: voter-file fields and household linkage,
Wikidata (only when the entry is born the voter's year), FEC donations, GDELT
news, and web, news and social-media searches. --depth sets how many searches
each voter costs (see queryplan.py).

Usage
  python profiler.py input.csv --report
  python profiler.py input.csv --depth deep --extra-terms obituary church

Budget: every SerpApi query costs one credit. The tool prints the estimated
cost and refuses to exceed --max-searches (default 60) per run.
"""
import argparse
import csv
import json
import os
import sys
import time

import parsers
import fec
import gdelt
import score
import serpapi
import queryplan
import records
import report
import webhits


def load_env():
    p = os.path.join(os.path.dirname(os.path.abspath(__file__)), ".env")
    if os.path.exists(p):
        for line in open(p, encoding="utf-8"):
            line = line.strip()
            if line and not line.startswith("#") and "=" in line:
                k, v = line.split("=", 1)
                os.environ.setdefault(k.strip(), v.strip())


def _search(eng, q, pages=1):
    try:
        if eng == "google":
            return serpapi.google(q, pages=pages)
        if eng == "google_news":
            return serpapi.google_news(q, pages=pages)
        if eng == "google_scholar":
            return serpapi.google_scholar(q)
        if eng == "youtube":
            return serpapi.youtube(q)
        if eng == "google_images":
            return serpapi.images(q)
        return {"error": f"unknown engine {eng}"}
    except Exception as e:
        return {"error": str(e)}


def run_plan(plan, delay=1.2, profile=None):
    """Run each search. A search with a `fallback` (the same one without the voter's place)
    runs again that way when nothing it found names the voter (see queryplan.py)."""
    out = {}
    for label, spec in plan:
        res = dict(_search(spec["engine"], spec.get("q"), spec.get("pages", 1)))
        res["query"] = spec.get("q")
        if (spec.get("fallback") and profile is not None and not res.get("error")
                and not webhits.names_them(profile, res.get("results"))):
            time.sleep(delay)
            again = _search(spec["engine"], spec["fallback"])
            res["fallback"] = spec["fallback"]
            if again.get("error"):
                res["note"] = f"the search without the place failed: {again['error']}"
            else:
                res["results"] = (res.get("results") or []) + (again.get("results") or [])
        out[label] = res
        print(f"    {label:22s} {len(res.get('results') or [])} results"
              + (" (and without the place)" if res.get("fallback") else ""))
        time.sleep(delay)
    return out


def birth_year(person):
    """The voter's birth year: from the voter file's birthdate, or from the L2 age."""
    if str(person.get("birth_year") or "").isdigit():
        return int(person["birth_year"])
    age = str(person.get("age") or "").strip()
    return time.gmtime().tm_year - int(age) if age.isdigit() else None


def build_profile(person, extra_terms=None, do_web=True, delay=1.2, depth="standard",
                  all_records=None, fec_lookup=True):
    """Everything public about one voter: voter file and household, Wikidata (when
    it is really them), FEC donations, news, and the open web and social media."""
    profile = {"person": person, "depth": depth, "caveats": []}

    if all_records:
        import household
        print("  household linkage...", end=" ", flush=True)
        profile["household"] = household.analyze(person, all_records)
        n = len(profile["household"]["co_residents"])
        print(f"{n} co-resident(s) at address")
        if n:
            profile["caveats"].append(
                "Co-residents are inferred from address only. A different surname at the "
                "same address is NOT evidence of a name change -- roommates, relatives, "
                "and new movers are indistinguishable to this method.")

    print("  Wikidata...", end=" ", flush=True)
    profile["records"] = records.voter_profile(person["full_name"], birth_year(person))
    if profile["records"].get("status") == "matched":
        ent = profile["records"]["entity"]
        print(f"{ent['qid']} ({ent.get('description')})")
        if ent.get("facts", {}).get("member_of_political_party"):
            profile["caveats"].append("Wikidata party affiliation is self-declared/curated and may lag.")
    elif profile["records"].get("status") == "error":
        print("lookup failed")
        profile["caveats"].append("Wikidata lookup FAILED -- whether this person has an entry is unknown.")
    else:
        print("no entry")

    if fec_lookup and person.get("city"):
        print("  FEC contributions...", end=" ", flush=True)
        variants = [f"{last}, {person['first_name']}" for last in
                    [person["last_name"], *(person.get("previous_last_names") or [])[:2]]]
        profile["fec"] = fec.contributions(
            person["first_name"], person["last_name"],
            city=person["city"] or None, state=person["state"] or None,
            variants=variants if len(variants) > 1 else None,
        )
        print(f"{len(profile['fec'].get('records', []))} records"
              + (f" ERR {profile['fec']['error']}" if profile["fec"].get("error") else ""))
        time.sleep(delay)
    else:
        profile["fec"] = {"records": [], "skipped": True,
                          "reason": "FEC_API_KEY is not set" if not fec_lookup
                          else "no city in the record to tell namesakes apart"}

    print("  GDELT articles...", end=" ", flush=True)
    profile["news"] = gdelt.articles(person["full_name"], person["city"], person["state"])
    print(f"{profile['news']['stats']['count']} articles / "
          f"{profile['news']['stats']['unique_domains']} outlets")
    tried = list((profile["news"]["stats"].get("per_query") or {}).values())
    if tried and all(isinstance(v, dict) and v.get("error") for v in tried):
        profile["news"]["error"] = tried[0]["error"]  # every query failed: unknown, not "no news"
    profile["co_occurring"] = gdelt.co_occurring(profile["news"]["articles"])
    time.sleep(delay)
    profile["timeline"], profile["tone"] = {}, {}
    if depth in ("standard", "deep"):
        print("  GDELT timeline...", end=" ", flush=True)
        profile["timeline"] = gdelt.timeline(person["full_name"], person["city"],
                                             mode="timelinevol", timespan="5y")
        print(f"{sum(len(s['points']) for s in profile['timeline'].get('series', []))} points")
        time.sleep(delay)
        print("  GDELT tone...", end=" ", flush=True)
        profile["tone"] = gdelt.tone_distribution(person["full_name"], person["city"])
        print(profile["tone"].get("average_tone", "n/a"))
        time.sleep(delay)

    if do_web:
        plan = queryplan.profile_plan(person, extra_terms, depth)
        print(f"  web search ({len(plan)} queries, est {queryplan.estimate_cost(plan)} credits)...")
        profile["web"] = webhits.organize(plan, run_plan(plan, delay=delay, profile=profile), profile)
    else:
        profile["web"] = webhits.organize([], {}, profile)

    profile["partisanship"] = score.score_person(person, profile["fec"])

    if profile["news"].get("error"):
        profile["caveats"].append(
            f"GDELT lookup FAILED ({profile['news']['error']}) — news coverage is UNKNOWN, not absent.")
    elif profile["news"]["stats"]["count"] == 0:
        profile["caveats"].append(
            "Zero GDELT mentions: normal for most voters, but a zero can also mean the "
            "name is too common/rare to match. GDELT's article list is a rolling recent window.")
    if profile["partisanship"].get("confidence", 0) < 0.4:
        profile["caveats"].append("Low-confidence partisanship: signals are thin or conflicting.")
    if profile["fec"].get("error"):
        profile["caveats"].append(
            f"FEC lookup failed ({profile['fec']['error']}) — donation history is UNKNOWN, "
            f"not absent. Retry later or set a real FEC_API_KEY.")
    if person.get("previous_last_names"):
        profile["caveats"].append(
            "Earlier last name(s) come from archived copies of the voter file (the same voter id "
            "under another last name) or from the uploaded list. FEC and the web and social "
            "searches also ran under them.")
    vm = person.get("voter_match") or {}
    if vm.get("how") and vm["how"] not in ("id", "unique", "disambiguated"):
        profile["caveats"].append(
            f"Not matched to the voter file ({vm.get('detail')}): this profile rests on the name and "
            "place in the upload alone.")
    elif vm.get("how") and not vm.get("confirmed"):
        profile["caveats"].append(f"Voter-file match unconfirmed: {vm.get('detail')}.")
    if webhits.all_hits(profile["web"]):
        profile["caveats"].append(
            "Web and social-media hits are matched on name and place, not identity. People-search "
            "sites and pages that don't name them (first and last name) are left out. "
            "'likely theirs' = their name and their city, county or ZIP appear; "
            "'same name' = the name appears but not their place, so it may be a namesake. "
            "Confirm before relying on any hit, especially for a common name.")
    if any(h.get("warning") for h in webhits.all_hits(profile["web"])):
        profile["caveats"].append(
            "Someone else at this address has the same first name and one of the voter's last names "
            "(often a parent): pages under that name are marked, since they may be about that person.")
    return profile


def searches_run(profile, planned):
    """SerpApi searches a profile cost: the plan plus any no-place retries."""
    web = profile.get("web") or {}
    return planned + sum(1 for s in web.get("searches") or [] if s.get("fallback"))


def main():
    load_env()
    ap = argparse.ArgumentParser(description="Voter profiler")
    ap.add_argument("input", help="L2 CSV export (vertical or wide layout)")
    ap.add_argument("--out", default="profiles")
    ap.add_argument("--mode", default=None, help=argparse.SUPPRESS)  # retired: every voter gets the full profile
    ap.add_argument("--web-search", action="store_true", help=argparse.SUPPRESS)  # retired: always on
    ap.add_argument("--enrich", action="store_true", help=argparse.SUPPRESS)  # retired: always on
    ap.add_argument("--no-web", action="store_true")
    ap.add_argument("--extra-terms", nargs="*", default=[])
    ap.add_argument("--delay", type=float, default=1.2)
    ap.add_argument("--depth", choices=list(queryplan.DEPTHS), default="standard")
    ap.add_argument("--report", action="store_true", help="also write a markdown dossier")
    ap.add_argument("--max-searches", type=int, default=60,
                    help="hard cap on SerpApi credits this run")
    args = ap.parse_args()

    acct = serpapi.account()
    if acct.get("error"):
        print(f"[warn] SerpApi account check failed: {acct['error']}")
    else:
        print(f"SerpApi: {acct.get('plan_name')} — {acct.get('total_searches_left')} searches left")

    os.makedirs(args.out, exist_ok=True)
    summary = []
    spent = 0
    all_records = list(parsers.parse_file(args.input))
    print(f"{len(all_records)} record(s) loaded")

    for i, person in enumerate(all_records, 1):
        print(f"[{i}] {person['full_name']} ({person['city']}, {person['state']})")
        do_web = not args.no_web
        est = queryplan.estimate_cost(queryplan.profile_plan(person, args.extra_terms, args.depth)) if do_web else 0
        if spent + est > args.max_searches:
            print(f"  skipped: would exceed --max-searches ({spent}+{est} > {args.max_searches})")
            continue

        profile = build_profile(person, extra_terms=args.extra_terms, do_web=do_web, delay=args.delay,
                                depth=args.depth, all_records=all_records)
        spent += searches_run(profile, est)

        vid = person["voter_id"] or f"record-{i}"
        with open(os.path.join(args.out, f"{vid}.json"), "w", encoding="utf-8") as f:
            json.dump(profile, f, indent=2, default=str)
        if args.report:
            with open(os.path.join(args.out, f"{vid}.md"), "w", encoding="utf-8") as f:
                f.write(report.render(profile))

        s = profile["partisanship"]
        print(f"  -> {vid}: {s['label']} ({s['score']}), conf {s['confidence']}, "
              f"news {profile['news']['stats']['count']}")
        summary.append(report.summary_row(profile))

    if summary:
        with open(os.path.join(args.out, "summary.csv"), "w", newline="", encoding="utf-8") as f:
            w = csv.DictWriter(f, fieldnames=list(summary[0].keys()))
            w.writeheader()
            w.writerows(summary)
        print(f"\nSummary: {os.path.join(args.out, 'summary.csv')}")
    print(f"SerpApi credits used this run: {spent} | cache hits: "
          f"{serpapi.stats().get('cache_hits', 0)}")


if __name__ == "__main__":
    main()