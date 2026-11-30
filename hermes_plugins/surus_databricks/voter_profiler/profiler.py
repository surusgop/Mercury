"""voter-profiler -- enrich voter records / public figures with public data.

Modes
  private (default)  Defensible layer for people who have not entered public
                     life: voter-file fields, FEC contributions, GDELT news
                     footprint, disambiguated web search. No platform
                     unmasking, no personal-records fishing.
  public             Public figures only: everything above plus Wikidata
                     facts/handles, Wikipedia lede, platform footprint,
                     press, scholar, video, images.

Usage
  python profiler.py input.csv --mode public --report
  python profiler.py input.csv --mode private
  python profiler.py input.csv --mode public --extra-terms obituary "city council"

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


def load_env():
    p = os.path.join(os.path.dirname(os.path.abspath(__file__)), ".env")
    if os.path.exists(p):
        for line in open(p, encoding="utf-8"):
            line = line.strip()
            if line and not line.startswith("#") and "=" in line:
                k, v = line.split("=", 1)
                os.environ.setdefault(k.strip(), v.strip())


def run_plan(plan, delay=1.2):
    out = {}
    for label, spec in plan:
        eng = spec["engine"]
        q = spec.get("q")
        try:
            if eng == "google":
                res = serpapi.google(q, pages=spec.get("pages", 1))
            elif eng == "google_news":
                res = serpapi.google_news(q, pages=spec.get("pages", 1))
            elif eng == "google_scholar":
                res = serpapi.google_scholar(q)
            elif eng == "youtube":
                res = serpapi.youtube(q)
            elif eng == "google_images":
                res = serpapi.images(q)
            else:
                res = {"error": f"unknown engine {eng}"}
            out[label] = res
        except Exception as e:
            out[label] = {"error": str(e)}
        print(f"    {label:22s} {len(res.get('results', []))} results")
        time.sleep(delay)
    return out


def build_profile(person, mode="private", extra_terms=None, do_web=True, delay=1.2,
                  depth="standard", all_records=None, enrich=False):
    profile = {"person": person, "mode": mode, "caveats": []}

    if mode == "private" and all_records:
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

    if mode == "public":
        print("  Wikidata / Wikipedia...", end=" ", flush=True)
        profile["records"] = records.public_figure_profile(person["full_name"])
        if profile["records"].get("status") == "matched":
            ent = profile["records"]["entity"]
            print(f"{ent['qid']} ({ent.get('description')})")
            if ent.get("facts", {}).get("member_of_political_party"):
                profile["caveats"].append(
                    "Wikidata party affiliation is self-declared/curated and may lag.")
        else:
            print("no match")
            profile["caveats"].append(
                "No Wikidata entity matched — identity not corroborated by a "
                "structured public record; treat web hits as unconfirmed.")

    if enrich:
        print("  FEC contributions...", end=" ", flush=True)
        profile["fec"] = fec.contributions(
            person["first_name"], person["last_name"],
            city=person["city"] or None, state=person["state"] or None,
        )
        print(f"{len(profile['fec'].get('records', []))} records"
              + (f" ERR {profile['fec']['error']}" if profile["fec"].get("error") else ""))
        time.sleep(delay)

        print("  GDELT articles...", end=" ", flush=True)
        profile["news"] = gdelt.articles(person["full_name"], person["city"], person["state"])
        print(f"{profile['news']['stats']['count']} articles / "
              f"{profile['news']['stats']['unique_domains']} outlets")
        profile["co_occurring"] = gdelt.co_occurring(profile["news"]["articles"])
        time.sleep(delay)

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
    else:
        profile["fec"] = {"records": [], "skipped": True}
        profile["news"] = {"articles": [], "stats": {"count": 0, "unique_domains": 0}, "skipped": True}
        profile["timeline"] = {}
        profile["tone"] = {}

    if do_web:
        plan = (queryplan.public_plan if mode == "public" else queryplan.private_plan)(person, extra_terms)
        print(f"  web search ({len(plan)} queries, est {queryplan.estimate_cost(plan)} credits)...")
        profile["web"] = run_plan(plan, delay=delay)
    else:
        profile["web"] = {}

    profile["partisanship"] = score.score_person(person, profile["fec"])

    if enrich and profile["news"]["stats"]["count"] == 0:
        profile["caveats"].append(
            "Zero GDELT mentions: normal for private individuals, but a zero can also "
            "mean the name is too common/rare to match — verify against a known figure.")
    if profile["partisanship"].get("confidence", 0) < 0.4:
        profile["caveats"].append("Low-confidence partisanship: signals are thin or conflicting.")
    if profile["fec"].get("error"):
        profile["caveats"].append(
            f"FEC lookup failed ({profile['fec']['error']}) — donation history is UNKNOWN, "
            f"not absent. Retry later or set a real FEC_API_KEY.")
    if enrich and profile["news"]["stats"]["count"] == 0:
        profile["caveats"].append(
            "GDELT article list is a rolling recent window, not a full history; use the "
            "5-year timeline for long-run volume.")
    if mode == "public" and any(v.get("results") for k, v in profile["web"].items()
                                if k.startswith("platform_")):
        profile["caveats"].append(
            "Platform sweeps match any page mentioning the name. Entries are tagged "
            "✔ own-official (Wikidata handle), ~ likely own (name in URL), · third-party "
            "mention — only ✔/~ should be treated as the subject's account.")
    if mode == "private":
        profile["caveats"].append(
            "Private mode intentionally omits platform-account unmasking and personal "
            "records (marriage/property/court). Those require a public-figure basis.")
    return profile


def main():
    load_env()
    ap = argparse.ArgumentParser(description="Voter / public-figure profiler")
    ap.add_argument("input", help="L2 CSV export (vertical or wide layout)")
    ap.add_argument("--out", default="profiles")
    ap.add_argument("--mode", choices=["private", "public"], default="private")
    ap.add_argument("--no-web", action="store_true")
    ap.add_argument("--web-search", action="store_true",
                    help="enable SerpApi web search in private mode (off by default: "
                         "for non-public people the hits are mostly data-broker noise)")
    ap.add_argument("--enrich", action="store_true",
                    help="in private mode, also run FEC + GDELT lookups (default: off — "
                         "voter-file fields + household linkage only, which keeps batch "
                         "runs fast and avoids name-collision noise)")
    ap.add_argument("--extra-terms", nargs="*", default=[])
    ap.add_argument("--delay", type=float, default=1.2)
    ap.add_argument("--depth", choices=["quick", "standard", "deep"], default="standard")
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
        print(f"[{i}] {person['full_name']} ({person['city']}, {person['state']}) [{args.mode}]")
        do_web = args.web_search and not args.no_web
        if not do_web:
            est = 0
        else:
            plan = (queryplan.public_plan if args.mode == "public" else queryplan.private_plan)(
                person, args.extra_terms)
            est = queryplan.estimate_cost(plan)
        if spent + est > args.max_searches:
            print(f"  skipped: would exceed --max-searches ({spent}+{est} > {args.max_searches})")
            continue

        profile = build_profile(person, mode=args.mode, extra_terms=args.extra_terms,
                                do_web=do_web, delay=args.delay, depth=args.depth,
                                all_records=all_records,
                                enrich=(args.mode == "public" or args.enrich))
        spent += est

        vid = person["voter_id"] or f"record-{i}"
        with open(os.path.join(args.out, f"{vid}.json"), "w", encoding="utf-8") as f:
            json.dump(profile, f, indent=2, default=str)
        if args.report:
            with open(os.path.join(args.out, f"{vid}.md"), "w", encoding="utf-8") as f:
                f.write(report.render(profile))

        s = profile["partisanship"]
        print(f"  -> {vid}: {s['label']} ({s['score']}), conf {s['confidence']}, "
              f"news {profile['news']['stats']['count']}")

        summary.append({
            "voter_id": vid, "name": person["full_name"], "mode": args.mode,
            "city": person["city"], "state": person["state"],
            "registered_party": person["registered_party"],
            "fec_dem": profile["fec"].get("dem_total", 0),
            "fec_rep": profile["fec"].get("rep_total", 0),
            "news_mentions": profile["news"]["stats"]["count"],
            "avg_tone": (profile.get("tone") or {}).get("average_tone"),
            "score": s["score"], "label": s["label"], "confidence": s["confidence"],
        })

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