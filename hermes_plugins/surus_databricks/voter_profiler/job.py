"""Run one voter-profiler job: python job.py <job_dir>

Started in the background by runner.py (Mercury's voter_profiler tool), in its own
process session, so a long roster keeps going when Hermes restarts.

  <job_dir>/job.json      what to run (written by runner.py)
  <job_dir>/status.json   progress, read by the agent's status tool and the chat page
  <job_dir>/out/          working files; the ledger that makes a rerun resume
  <job_dir>/job.log       the pipeline's own progress lines

Two kinds of job:
  screen   a roster of names (officials, filers, candidates): web screening, partisan
           leaning with its reasons, and a conservative voter-file match carrying the
           state file id and external (L2) id. The SEI workflow, for any IL/WI/MI county.
  dossier  people to profile: an L2 export, a screening or match result, a list of
           voter ids, or plain names (matched to the voter file by name; resolve.py).
           A full profile for every voter (profiler.py): voter file and household,
           FEC, news, web and social media; `depth` sets the searches per voter.

When a job finishes, its deliverables are copied to the chat's files on the Volume,
where the chat page lists them.
"""
import csv
import json
import os
import re
import sys
import time
import traceback
import zipfile
from pathlib import Path

HERE = Path(__file__).resolve().parent


def use_profiler_modules():
    """The pipeline's modules import each other by plain name (screening, serpapi...).
    Only this background process puts their folder on sys.path."""
    if str(HERE) not in sys.path:
        sys.path.insert(0, str(HERE))


class Job:
    def __init__(self, job_dir):
        self.dir = Path(job_dir)
        self.spec = json.loads((self.dir / "job.json").read_text(encoding="utf-8"))
        self.out = self.dir / "out"
        self.out.mkdir(parents=True, exist_ok=True)
        self.warning = None
        self.status_path = self.dir / "status.json"
        try:
            self.status = json.loads(self.status_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            self.status = {}
        self.status.update(state="running", pid=os.getpid(), started_at=self.status.get("started_at") or time.time(),
                           error=None, finished_at=None)
        self.save()

    def save(self, **fields):
        self.status.update(fields, heartbeat=time.time())
        tmp = self.status_path.with_suffix(".tmp")
        tmp.write_text(json.dumps(self.status, indent=2, default=str), encoding="utf-8")
        os.replace(tmp, self.status_path)

    @property
    def stem(self):
        return re.sub(r"[^A-Za-z0-9_-]+", "_", Path(self.spec["input_name"]).stem).strip("_") or "list"


# ── input ─────────────────────────────────────────────────────────────────────
def _split_name(full):
    """'Lee, Ann M.' or 'Ann M. Lee' -> (first incl. middle initial, last)."""
    full = (full or "").strip()
    if "," in full:
        last, first = [x.strip() for x in full.split(",", 1)]
        return first, last
    parts = full.split()
    if len(parts) < 2:
        return "", full
    suffix = parts[-1].rstrip(".").upper() in {"JR", "SR", "II", "III", "IV"}
    last = parts[-2] if suffix and len(parts) > 2 else parts[-1]
    first = " ".join(parts[:-2] if suffix and len(parts) > 2 else parts[:-1])
    return first, last


def load_roster(path):
    """Rows of first/last/position/years (+ city) from a roster CSV, whatever its headers."""
    with open(path, newline="", encoding="utf-8-sig", errors="replace") as f:
        rows = list(csv.DictReader(f))
    people = []
    for r in rows:
        low = {re.sub(r"[^a-z]", " ", (k or "").lower()).strip(): (v or "").strip() for k, v in r.items() if k}
        first = low.get("first name") or low.get("first") or low.get("given name") or low.get("firstname") or ""
        last = low.get("last name") or low.get("last") or low.get("surname") or low.get("lastname") or ""
        if not (first or last):
            full = low.get("name") or low.get("full name") or low.get("fullname") or ""
            first, last = _split_name(full)
        if not (first or last):
            continue
        people.append({
            "first": first, "last": last,
            "position": low.get("position") or low.get("title") or low.get("role") or low.get("office") or "",
            "years": low.get("years filed") or low.get("years") or "",
            "city": low.get("city") or low.get("residence city") or "",
        })
    # One row per name: the ledger and the voter match are keyed by "First Last".
    seen, unique = set(), []
    for p in people:
        key = f"{p['first']} {p['last']}"
        if key not in seen:
            seen.add(key)
            unique.append(p)
    return unique


# ── screening (screen.py's loop, resumable and reporting progress) ────────────
def _ledger(out):
    ev_path, csv_path = out / "evidence.json", out / "screening.csv"
    ev = {}
    if ev_path.exists():
        ev = {f"{r['first']} {r['last']}": r for r in json.loads(ev_path.read_text(encoding="utf-8"))}
    return ev_path, csv_path, ev


SCREEN_FIELDS = ["last", "first", "position", "years", "verdict", "confidence",
                 "partisan_score", "partisan_label", "partisan_confidence", "partisan_basis",
                 "gov_urls", "news_urls", "linkedin_urls", "broker_count", "credits"]


def _write_ledger(ev_path, csv_path, ev):
    tmp = ev_path.with_suffix(".tmp")
    tmp.write_text(json.dumps(list(ev.values()), indent=2, default=str), encoding="utf-8")
    os.replace(tmp, ev_path)
    with open(csv_path, "w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=SCREEN_FIELDS, extrasaction="ignore")
        w.writeheader()
        for r in ev.values():
            w.writerow({**r, **{k: " | ".join(r.get(k) or []) for k in ("gov_urls", "news_urls", "linkedin_urls")}})


def screen_one(r, opts):
    import ballotpedia
    import fec
    import partisan
    import screening

    res = screening.screen_person(r["first"], r["last"], r["position"],
                                  do_second_query=not opts.get("one_query"))
    texts = [f"{e.get('title', '')}. {e.get('snippet', '')}" for e in res.get("evidence", []) if e.get("name_match")]
    if opts.get("tavily"):
        tv = screening.tavily_verify(r["first"], r["last"], r["position"])
        if not tv.get("error"):
            res["evidence"] = res.get("evidence", []) + tv.get("evidence", [])
            texts += tv.get("texts", [])
            for e in tv.get("evidence", []):
                if not (e.get("name_match") and e.get("role_match")):
                    continue
                key = "gov_urls" if e["kind"].endswith("_gov") else "news_urls" if e["kind"].endswith("_news") else None
                if key:
                    res.setdefault(key, [])
                    if e["url"] not in res[key] and len(res[key]) < 3:
                        res[key].append(e["url"])
            rank = {"no_signal": 0, "ambiguous": 1, "likely": 2, "confirmed_official": 3}
            if tv.get("verdict") and rank[tv["verdict"]] > rank.get(res["verdict"], 0):
                res["verdict"] = tv["verdict"]
                res["confidence"] = "medium" if tv["verdict"] == "confirmed_official" else "low"
        if opts.get("partisan_deep"):
            tp = screening.tavily_partisan(r["first"], r["last"], r["position"])
            if not tp.get("error"):
                texts += tp.get("texts", [])
                res["evidence"] = res.get("evidence", []) + tp.get("evidence", [])
    fec_data = None
    if opts.get("fec") and r.get("city"):
        # Only with a city: a name + state alone collides on every common name.
        import jurisdiction
        fec_data = fec.contributions(r["first"], r["last"], city=r["city"], state=jurisdiction.state())
    extra = []
    if opts.get("ballotpedia"):
        bp = ballotpedia.lookup(r["first"], r["last"], role_words=screening.specific_role_words(r["position"]))
        if bp.get("nonpartisan_only"):
            res["nonpartisan_office"] = True
        elif bp.get("tags") and not bp.get("error"):
            extra = [{"value": bp["score"], "weight": bp["weight"], "basis": bp["basis"]}]
    ps = partisan.score(texts, r["first"], r["last"], fec_data=fec_data, extra_signals=extra)
    if res.get("nonpartisan_office") and ps["score"] is None:
        ps = {"score": None, "label": "nonpartisan office", "confidence": 0.0, "signals": ps.get("signals", [])}
    return {
        **r, "verdict": res.get("verdict"), "confidence": res.get("confidence"), "credits": res.get("credits", 0),
        "gov_urls": res.get("gov_urls") or [], "news_urls": res.get("news_urls") or [],
        "linkedin_urls": res.get("linkedin_urls") or [], "broker_count": res.get("broker_count", 0),
        "error": res.get("error"), "nonpartisan_office": bool(res.get("nonpartisan_office")),
        "partisan_score": ps["score"], "partisan_label": ps["label"], "partisan_confidence": ps["confidence"],
        "partisan_basis": "; ".join(s["basis"][:90] for s in ps["signals"][:2]),
        "evidence": res.get("evidence", []),
    }


def run_screen(job):
    import finalize
    import match
    import merge_final
    import screening
    import serpapi

    opts = job.spec.get("options") or {}
    people = screening.prioritize(load_roster(job.spec["input"]))
    if not people:
        raise ValueError("no names found: the file needs first and last name columns (or one name column)")
    if opts.get("limit"):
        people = people[:int(opts["limit"])]
    ev_path, csv_path, ev = _ledger(job.out)
    only = {v for v in (opts.get("only_verdicts") or []) if v}
    todo = [p for p in people
            if (f"{p['first']} {p['last']}" not in ev) or (only and ev[f"{p['first']} {p['last']}"].get("verdict") in only)]
    credits = sum(int(r.get("credits") or 0) for r in ev.values())
    job.save(phase="screening", total=len(people), done=len(people) - len(todo), searches=credits,
             message=f"Screening {len(todo)} of {len(people)} names")
    budget = opts.get("budget")
    for i, p in enumerate(todo, 1):
        if budget and credits + 2 > int(budget):
            job.save(message=f"Stopped at the budget of {budget} searches")
            break
        try:
            row = screen_one(p, opts)
        except Exception as exc:  # one person failing must not end the run
            row = {**p, "verdict": "error", "error": f"{type(exc).__name__}: {exc}", "credits": 0}
        ev[f"{p['first']} {p['last']}"] = row
        credits += int(row.get("credits") or 0)
        _write_ledger(ev_path, csv_path, ev)
        job.save(done=len(people) - len(todo) + i, searches=credits, cache_hits=serpapi.stats().get("cache_hits", 0),
                 message=f"Screened {p['first']} {p['last']}: {row.get('verdict')}")
        time.sleep(float(opts.get("delay", 0.5)))

    if not ev:
        raise RuntimeError("nothing was screened; check the SerpApi key and its remaining searches")
    finalize.main(str(job.out), total=len(people), title=job.spec.get("title") or "Roster screening")
    screened = {f"{r['first']} {r['last']}": r for r in csv.DictReader(open(csv_path, encoding="utf-8"))}

    job.save(phase="voter file", message="Matching names to the voter file on the Databricks cluster")
    try:
        matches = match.enrich(people)
        voter_note = None
    except Exception as exc:  # the web results are still worth delivering
        matches, voter_note = {}, f"voter-file match failed: {exc}"
    records = [m["record"] for m in matches.values() if isinstance(m, dict) and m.get("record")]
    if records:
        import previous_names
        try:
            previous_names.attach(records)
        except Exception as exc:  # the match itself is still good
            voter_note = "; ".join(x for x in (voter_note, f"earlier last names not looked up: {exc}") if x)
    (job.out / "voter_match.json").write_text(json.dumps(matches, indent=2, default=str), encoding="utf-8")

    rows = merge_final.merge(people, screened, matches)
    final = job.out / f"{job.stem}_screened.csv"
    merge_final.write_csv(rows, final)
    report = job.out / f"{job.stem}_screening_report.md"
    report.write_text((job.out / "partisan_report.md").read_text(encoding="utf-8")
                      + (f"\n\n> {voter_note}\n" if voter_note else ""), encoding="utf-8")
    evidence = job.out / f"{job.stem}_evidence.json"
    evidence.write_text(ev_path.read_text(encoding="utf-8"), encoding="utf-8")
    return [final, report, evidence], {**merge_final.summary(rows), "searches": credits,
                                       **({"warning": voter_note} if voter_note else {})}


# ── dossiers (profiler.py) ────────────────────────────────────────────────────
def load_people(job):
    """(people to profile, all records for household linkage). Every row is tied to its
    voter (resolve.py): an id in the upload is kept as given, a name is matched with the
    screening matcher, and the voter's full row comes from the voter file."""
    import resolve
    people, records, counts = resolve.resolve(job.spec["input"], warn=lambda note: _warn(job, note))
    if not people:
        raise ValueError("no people found: upload an L2 export, a screening or match result, or a list "
                         "with first and last names (state_file_id or external_id columns are used when present)")
    job.voter_counts = counts
    job.save(message=resolve.describe(counts))
    return _with_previous_names(job, people), records


def _warn(job, note):
    job.warning = f"{job.warning}; {note}" if job.warning else note
    job.save(message=note)


def _with_previous_names(job, people):
    """Earlier last names from the archived voter-file snapshots (previous_names.py)."""
    import previous_names
    try:
        n = previous_names.attach(people)
        job.save(message=f"{n} of {len(people)} have an earlier last name")
    except Exception as exc:  # the dossiers are still worth delivering (with any names the upload gave)
        for p in people:
            p.setdefault("previous_names", [])
            p["previous_last_names"] = [x["last_name"] for x in p["previous_names"]]
        _warn(job, f"earlier last names not looked up: {exc}")
    return people


def run_dossiers(job):
    """A full profile for every voter: voter file and household, Wikidata, FEC, news,
    and web and social-media searches (`depth` sets how many searches each costs)."""
    import profiler
    import queryplan
    import report
    import serpapi

    opts = job.spec.get("options") or {}
    depth = opts.get("depth") if opts.get("depth") in queryplan.DEPTHS else "standard"
    job.save(phase="loading", message="Reading the voter records")
    people, records = load_people(job)
    if opts.get("limit"):
        people = people[:int(opts["limit"])]
    folder = job.out / "dossiers"
    folder.mkdir(exist_ok=True)
    extra_terms = [str(t) for t in (opts.get("extra_terms") or [])][:queryplan.MAX_EXTRA_TERMS]
    summary, spent = [], 0
    job.save(phase="dossiers", total=len(people), done=0, searches=0, message=f"Profiling {len(people)} people")
    for i, person in enumerate(people, 1):
        vid = re.sub(r"[^A-Za-z0-9_-]", "_", person.get("voter_id") or person.get("state_file_id") or f"record-{i}")
        path = folder / f"{vid}.json"
        if path.exists():  # resumed run: already done
            profile = json.loads(path.read_text(encoding="utf-8"))
        else:
            est = queryplan.estimate_cost(queryplan.profile_plan(person, extra_terms, depth))
            if opts.get("budget") and spent + est > int(opts["budget"]):
                job.save(message=f"Stopped at the budget of {opts['budget']} searches")
                break
            profile = profiler.build_profile(person, extra_terms=extra_terms, do_web=True,
                                             delay=float(opts.get("delay", 1.2)), depth=depth,
                                             all_records=records, fec_lookup=bool(opts.get("fec")))
            spent += profiler.searches_run(profile, est)
            path.write_text(json.dumps(profile, indent=2, default=str), encoding="utf-8")
            (folder / f"{vid}.md").write_text(report.render(profile), encoding="utf-8")
        summary.append(report.summary_row(profile))
        job.save(done=i, searches=spent, cache_hits=serpapi.stats().get("cache_hits", 0),
                 message=f"Profiled {(profile.get('person') or person).get('full_name')}")
    csv_path = job.out / f"{job.stem}_dossier_summary.csv"
    with open(csv_path, "w", newline="", encoding="utf-8") as f:
        fields = list(summary[0].keys()) if summary else ["state_file_id", "external_id", "name"]
        w = csv.DictWriter(f, fieldnames=fields)
        w.writeheader()
        w.writerows(summary)
    zip_path = job.out / f"{job.stem}_dossiers.zip"
    with zipfile.ZipFile(zip_path, "w", zipfile.ZIP_DEFLATED) as z:
        for f in sorted(folder.iterdir()):
            z.write(f, f.name)
    return [csv_path, zip_path], {"people": len(summary), "depth": depth, "searches": spent,
                                  "voter_file": getattr(job, "voter_counts", {}),
                                  "likely_theirs": sum(1 for r in summary if r.get("likely_theirs")),
                                  **({"warning": job.warning} if job.warning else {})}


# ── delivery ──────────────────────────────────────────────────────────────────
def check_databricks():
    """Before any paid search: the voter-file match and the delivery both need Databricks,
    so a job that can't use it stops here instead of after the searches are spent."""
    if os.environ.get("VOTER_PROFILER_NO_UPLOAD"):
        return
    import cluster
    try:
        cluster.executor()
    except Exception as exc:
        raise RuntimeError(f"the profiler job can't use Databricks ({type(exc).__name__}: {exc}); "
                           "nothing was searched") from exc


def deliver(job, paths):
    """Copy the deliverables to the chat's files (the Volume exports folder)."""
    import cluster
    if os.environ.get("VOTER_PROFILER_NO_UPLOAD"):
        return [p.name for p in paths]
    ex = cluster.executor()
    exports = f"{ex.chat_dir(job.spec['chat_folder'])}/exports"
    for p in paths:
        ex.client.upload_file(f"{exports}/{p.name}", p)
    return [p.name for p in paths]


def main(job_dir):
    use_profiler_modules()
    job = Job(job_dir)
    import jurisdiction
    try:
        jurisdiction.configure(job.spec.get("state") or "", job.spec.get("county"))
        check_databricks()
        if job.spec["kind"] == "screen":
            paths, result = run_screen(job)
        elif job.spec["kind"] == "dossier":
            paths, result = run_dossiers(job)
        else:
            raise ValueError(f"unknown job kind {job.spec['kind']!r}")
        job.save(phase="delivering", message="Saving the results to the chat's files")
        outputs = deliver(job, paths)
        job.save(state="done", phase="done", outputs=outputs, result=result, finished_at=time.time(),
                 message="Finished")
    except Exception as exc:
        traceback.print_exc()
        job.save(state="failed", error=f"{type(exc).__name__}: {exc}", finished_at=time.time(),
                 message="Failed")
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1]))
