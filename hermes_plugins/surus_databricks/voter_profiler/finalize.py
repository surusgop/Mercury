"""Add role_class / nonpartisan flags to the CSV and write the partisan report.

Mercury: main(outdir, total, title) is called by the job runner; the place and the
roster size come from the run instead of the SEI list.
"""
import csv
import json
import os
import sys
from collections import Counter, defaultdict

import jurisdiction
import screening


def main(outdir, total=None, title=None):
    csv_path = os.path.join(outdir, "screening.csv")
    ev_path = os.path.join(outdir, "evidence.json")
    rows = list(csv.DictReader(open(csv_path, encoding="utf-8")))
    ev = {f"{r['first']} {r['last']}": r for r in json.load(open(ev_path, encoding="utf-8"))}

    for r in rows:
        key = f"{r['first']} {r['last']}"
        r["role_class"] = screening.classify_role(r["position"])
        r["nonpartisan_office"] = "yes" if ev.get(key, {}).get("nonpartisan_office") else ""
        # Make each kind of blank explicit instead of lumping them all as "no signal"
        if r.get("verdict") == "error":
            r["partisan_label"] = "not screened (API quota)"
        elif r.get("partisan_label") in ("no signal", "", None):
            if r["nonpartisan_office"]:
                r["partisan_label"] = "nonpartisan office"
            elif r["role_class"] == "staff":
                r["partisan_label"] = "n/a (civil service)"

    fields = list(rows[0].keys())
    with open(csv_path, "w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=fields, extrasaction="ignore")
        w.writeheader()
        w.writerows(rows)

    n = len(rows)
    by_role = Counter(r["role_class"] for r in rows)
    scored = [r for r in rows if r.get("partisan_score") not in ("", None)]
    labels = Counter(r["partisan_label"] for r in rows)

    total = total or n
    L = [f"# {title or 'Roster screening'} — {jurisdiction.place_label()}", "",
         f"**{n} of {total} people screened.** Input was name + position only (no address); "
         f"the voter-file match is in the CSV.", ""]

    L.append("## Identity resolution")
    L.append("")
    L.append("| Verdict | Count | Share |")
    L.append("|---|---|---|")
    for k, v in Counter(r["verdict"] for r in rows).most_common():
        L.append(f"| {k} | {v} | {v / n * 100:.0f}% |")
    L.append("")

    L.append("## Who is on this list")
    L.append("")
    L.append("| Role class | Count | Party score meaningful? |")
    L.append("|---|---|---|")
    L.append(f"| Elected | {by_role.get('elected', 0)} | yes — partisan leaning is a real question |")
    L.append(f"| Board / commission | {by_role.get('board_or_commission', 0)} | partly — often appointed, sometimes partisan |")
    L.append(f"| Staff | {by_role.get('staff', 0)} | no — career civil service |")
    L.append("")
    L.append("_Party leaning is not a meaningful attribute for a career civil servant, so "
             "blank scores for staff are correct, not missing data._")
    L.append("")

    L.append("## Partisan leaning")
    L.append("")
    L.append("| Label | Count |")
    L.append("|---|---|")
    for k, v in labels.most_common():
        L.append(f"| {k} | {v} |")
    L.append("")
    L.append(f"{len(scored)} of {n} people produced a partisan signal "
             f"({len(scored) / n * 100:.0f}%).")
    L.append("")

    if scored:
        L.append("### Scored people")
        L.append("")
        L.append("| Name | Position | Class | Score | Label | Conf | Basis |")
        L.append("|---|---|---|---|---|---|---|")
        for r in sorted(scored, key=lambda x: -float(x.get("partisan_confidence") or 0)):
            L.append(f"| {r['first']} {r['last']} | {r['position'][:40]} | {r['role_class'][:12]} | "
                     f"{float(r['partisan_score']):+.2f} | {r['partisan_label']} | "
                     f"{r['partisan_confidence']} | {(r['partisan_basis'] or '')[:80]} |")
        L.append("")

    np_rows = [r for r in rows if r["nonpartisan_office"]]
    if np_rows:
        L.append(f"### Confirmed nonpartisan offices ({len(np_rows)})")
        L.append("_Ballotpedia lists these offices as nonpartisan. That is a finding, not a gap: "
                 "their party does not appear on the ballot._")
        L.append("")
        for r in np_rows[:20]:
            L.append(f"- {r['first']} {r['last']} — {r['position'][:50]}")
        L.append("")

    L.append("## Method")
    L.append("- Identity: SerpApi discovery query, then Tavily page-content verification "
             "(name + specific role must both appear).")
    L.append("- Party: Ballotpedia party tags (profile page authoritative, row-parsed), "
             "anchored label/endorsement patterns, FEC donations when a key is present.")
    L.append("- **Blank score = no evidence found.** Never a 0.0 placeholder, which would "
             "read as 'moderate' and corrupt the dataset.")

    path = os.path.join(outdir, "partisan_report.md")
    open(path, "w", encoding="utf-8").write("\n".join(L))
    print(json.dumps({"rows": n, "by_role": dict(by_role), "labels": dict(labels)}, indent=2))
    print(f"wrote {path}")
