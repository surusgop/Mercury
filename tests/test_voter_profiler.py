"""The voter profiler inside Mercury (hermes_plugins/surus_databricks/voter_profiler):
any IL/WI/MI county instead of Milwaukee, the voter-file match on the chatbot's
cluster with state file and external ids, background jobs that resume, and the
agent's tools. Every web API and the cluster are faked; nothing leaves the box."""

from __future__ import annotations

import csv
import importlib.util
import json
import os
import subprocess
import sys
import tempfile
import types
import unittest
import zipfile
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
VP = ROOT / "hermes_plugins" / "surus_databricks" / "voter_profiler"
for path in (str(ROOT), str(VP), str(Path(__file__).parent)):
    if path not in sys.path:
        sys.path.insert(0, path)

import cluster  # noqa: E402  (the profiler's modules import each other by plain name)
import gdelt  # noqa: E402
import webhits  # noqa: E402
import report  # noqa: E402
import profiler  # noqa: E402
import household  # noqa: E402
import job as jobmod  # noqa: E402
import jurisdiction  # noqa: E402
import match  # noqa: E402
import merge_final  # noqa: E402
import previous_names  # noqa: E402
import queryplan  # noqa: E402
import records  # noqa: E402
import screening  # noqa: E402
import serpapi  # noqa: E402
import tavily  # noqa: E402
import mercury_chat as mc  # noqa: E402
import hermes_plugins.surus_databricks as plugin  # noqa: E402

ROSTER = ("Last Name,First Name,Position,Years Filed\n"
          "Lee,Ann,\"Supervisor, 5th District\",\"2024, 2025\"\n"
          "Ray,Bo M.,Planning Commission Member,2025\n"
          "Lee,Ann,\"Supervisor, 5th District\",2024\n")


def voter(first, last, sfid, ext, county="COOK", district="COOK CNTY DIST 05", middle="", born="1970-01-01",
          address="1 MAIN ST", zip_code="60601"):
    return {"state_file_id": sfid, "external_id": ext, "first_name": first, "last_name": last,
            "middle_name": middle, "birthdate": born, "registered_at": "2010-01-01", "sex": "F", "city": "CHICAGO",
            "zip": zip_code, "county": county, "precinct": "P1", "county_district": district,
            "state_upper_district": 3, "state_lower_district": 5, "ward": None, "address1": address, "state": "IL"}


def nora(**over):
    """A made-up voter in the situation where a dossier lost the maiden name."""
    return {**voter("Nora", "Quill", "SF268", "LALIL268", middle="Jean", born="1997-02-19",
                    address="1 ELM ST", zip_code="60067"), "city": "PALATINE", **over}


BRANDT = [{"external_id": "LALIL268", "state_file_id": "SF268", "previous_last_name": "BRANDT",
          "first_seen": "2024-09-23", "last_seen": "2026-02-09"}]


class JurisdictionTests(unittest.TestCase):
    def tearDown(self):
        jurisdiction.configure("WI", "Milwaukee")

    def test_the_place_replaces_milwaukee_everywhere(self):
        jurisdiction.configure("il", "Cook County")
        self.assertEqual((jurisdiction.state(), jurisdiction.county(), jurisdiction.place()),
                         ("IL", "Cook", '"Cook County"'))
        queries = dict(screening.queries_for("Ann", "Lee", "Supervisor, 5th District"))
        self.assertEqual(queries["county"], '"Ann Lee" "Cook County"')
        self.assertIn("cookcounty", jurisdiction.gov_hints())
        self.assertIn("chicagotribune.com", jurisdiction.news_hints())
        self.assertNotIn("jsonline.com", jurisdiction.news_hints())
        self.assertEqual(screening._classify("https://www.cookcountyil.gov/x", "", ""), "gov")
        self.assertNotIn("cook", screening.position_keywords("Cook County Board Treasurer"))
        jurisdiction.configure("MI")  # statewide
        self.assertEqual(jurisdiction.place(), '"Michigan"')
        self.assertEqual(dict(screening.queries_for("A", "B", ""))["county"], '"A B" "Michigan"')
        jurisdiction.configure("WI", "Milwaukee")
        self.assertIn("urbanmilwaukee.com", jurisdiction.news_hints())  # the original local list
        with self.assertRaises(ValueError):
            jurisdiction.configure("OH")


class VoterMatchTests(unittest.TestCase):
    def setUp(self):
        jurisdiction.configure("IL", "Cook")
        self.addCleanup(jurisdiction.configure, "WI", "Milwaukee")

    def test_only_candidates_come_back_from_the_cluster(self):
        sql = match.candidate_sql([{"first": "Ann", "last": "O'Lee"}, {"first": "Bo M.", "last": "Ray"},
                                   {"first": "", "last": "Nofirst"}])
        self.assertIn("`registered_address.state` = 'IL'", sql)
        self.assertIn("('OLEE', 'ANN')", sql)       # letters only: safe in SQL
        self.assertIn("('RAY', 'BO')", sql)         # the middle initial is a tiebreak, not a key
        self.assertNotIn("NOFIRST", sql)
        self.assertIn("v.state_file_id, v.external_id", sql)
        self.assertIsNone(match.candidate_sql([{"first": "", "last": ""}]))

    def test_ids_ride_along_and_ambiguity_is_never_resolved_by_convenience(self):
        rows = [voter("ANN", "LEE", "SF1", "LALIL1", district="COOK CNTY DIST 05"),
                voter("ANN", "LEE", "SF2", "LALIL2", district="COOK CNTY DIST 09"),
                voter("BO", "RAY", "SF3", "LALIL3", middle="MARK"),
                voter("BO", "RAY", "SF4", "LALIL4", middle="JAMES"),
                voter("CY", "DEE", "SF5", "LALIL5", county="DUPAGE"), voter("CY", "DEE", "SF6", "LALIL6")]
        people = [{"first": "Ann", "last": "Lee", "position": "Supervisor, 5th District"},
                  {"first": "Bo M.", "last": "Ray", "position": "Member"},
                  {"first": "Cy", "last": "Dee", "position": "Clerk"},
                  {"first": "Di", "last": "Zed", "position": "Clerk"}]
        out = match.enrich(people, rows=rows)
        self.assertEqual((out["Ann Lee"]["confidence"], out["Ann Lee"]["record"]["state_file_id"]),
                         ("disambiguated", "SF1"))  # district 5 from the office title
        self.assertEqual(out["Bo M. Ray"]["record"]["external_id"], "LALIL3")  # middle initial
        self.assertEqual(out["Cy Dee"]["record"]["state_file_id"], "SF6")  # Cook County residence
        self.assertEqual(out["Di Zed"]["confidence"], "no_match")
        self.assertIn("Illinois", out["Di Zed"]["reason"])
        merged = merge_final.merge(people, {}, out)
        self.assertEqual((merged[0]["voter_state_file_id"], merged[0]["voter_external_id"]), ("SF1", "LALIL1"))
        self.assertIn("no record found in Illinois", merged[3]["sources_reasoning"])
        self.assertIn("Illinois has no party registration", merged[0]["sources_reasoning"])
        self.assertIn("No score emitted", merged[0]["sources_reasoning"])  # blank is not a midpoint

    def test_the_lists_city_breaks_a_tie_and_never_invents_one(self):
        idx = match.index_rows([{**voter("EVA", "MOSS", "SF1", "LALIL1"), "city": "PALATINE"},
                                {**voter("EVA", "MOSS", "SF2", "LALIL2"), "city": "EVANSTON"}])
        got = match.match_person("Eva", "Moss", "", idx, city="Palatine")
        self.assertEqual((got["confidence"], got["record"]["state_file_id"]), ("disambiguated", "SF1"))
        self.assertIn("city Palatine", got["reason"])
        self.assertEqual(match.match_person("Eva", "Moss", "", idx, city="Geneva")["confidence"], "ambiguous")
        self.assertEqual(match.match_person("Eva", "Moss", "", idx)["confidence"], "ambiguous")


class RosterTests(unittest.TestCase):
    def test_rosters_with_different_headers(self):
        with tempfile.TemporaryDirectory() as d:
            p = Path(d) / "r.csv"
            p.write_text(ROSTER, encoding="utf-8")
            people = jobmod.load_roster(p)
            self.assertEqual([(x["first"], x["last"]) for x in people], [("Ann", "Lee"), ("Bo M.", "Ray")])
            self.assertEqual(people[0]["position"], "Supervisor, 5th District")
            p.write_text("Name,Title,City\n\"Lee, Ann\",Clerk,Evanston\nBo Ray Jr.,Mayor,\n", encoding="utf-8")
            people = jobmod.load_roster(p)
            self.assertEqual([(x["first"], x["last"], x["city"]) for x in people],
                             [("Ann", "Lee", "Evanston"), ("Bo", "Ray", "")])


class PreviousNamesTests(unittest.TestCase):
    SNAPSHOTS = [
        {"table_catalog": "illinois", "table_schema": "archive", "table_name": "l2_vc_bronze_2024a", "created": "2024-09-23"},
        {"table_catalog": "michigan", "table_schema": "archive", "table_name": "l2_vc_bronze_2026a", "created": "2026-02-02"},
        {"table_catalog": "illinois", "table_schema": "archive", "table_name": "l2_vc_bronze_2024a_backup", "created": "2024-09-24"},
        {"table_catalog": "dev", "table_schema": "archive", "table_name": "l2_vc_bronze_2025a", "created": "2025-01-01"},
    ]

    def test_the_build_statement_unions_every_state_snapshot(self):
        sql = previous_names.build_sql(self.SNAPSHOTS)
        self.assertTrue(sql.startswith("CREATE OR REPLACE TABLE universal.deltatables.vcs_previous_names"))
        self.assertEqual(sql.count("UNION ALL"), 1)  # the backup copy and the dev catalog are left out
        self.assertIn("SELECT 'IL' AS state, '2024a' AS snapshot, DATE'2024-09-23' AS snapshot_date", sql)
        self.assertIn("FROM michigan.archive.l2_vc_bronze_2026a", sql)
        self.assertIn("FROM universal.deltatables.vcs_gold", sql)
        for guard in ("seen.last_key <> cur.last_key", "array_contains(seen.first_keys, cur.first_key)",
                      "abs(seen.birth_year - cur.birth_year) <= 1", "THEN 'spelling' ELSE 'name change'"):
            self.assertIn(guard, sql)
        self.assertIn("l2\\_vc\\_bronze\\_%", previous_names.discover_sql())
        with self.assertRaises(ValueError):
            previous_names.build_sql([{**self.SNAPSHOTS[0], "table_name": "x; DROP TABLE y"}])
        with self.assertRaises(ValueError):
            previous_names.build_sql([])

    def test_lookup_returns_real_changes_newest_first_and_quotes_ids_safely(self):
        seen = []
        rows = [{"external_id": "LALIL1", "previous_last_name": "SMITH", "first_seen": "2024-09-23", "last_seen": "2024-12-18"},
                {"external_id": "LALIL1", "previous_last_name": "JONES", "first_seen": "2025-03-10", "last_seen": "2026-05-20"}]
        got = previous_names.lookup(["LALIL1", "LALIL1", "x'); DROP TABLE t; --"],
                                    query=lambda sql: (seen.append(sql), rows)[1])
        self.assertIn("change_kind = 'name change'", seen[0])
        self.assertIn("IN ('LALIL1', 'xDROPTABLEt--')", seen[0])
        self.assertEqual([x["last_name"] for x in got["LALIL1"]], ["JONES", "SMITH"])
        self.assertEqual(previous_names.lookup([], query=lambda sql: 1 / 0), {})


class PreviousNamesByEitherIdTests(unittest.TestCase):
    def test_a_state_file_id_alone_finds_the_earlier_name_and_the_uploads_names_are_kept(self):
        seen = []
        rows = [{"external_id": "LALIL1", "state_file_id": "SF1", "previous_last_name": "SMITH",
                 "first_seen": "2024-09-23", "last_seen": "2025-03-10"}]
        people = [{"state_file_id": "SF1", "external_id": "", "last_name": "LEE",
                   "previous_names": [{"last_name": "Smith", "source": "upload"},
                                      {"last_name": "Jones", "source": "upload"}]}]
        self.assertEqual(previous_names.attach(people, query=lambda sql: (seen.append(sql), rows)[1]), 1)
        self.assertIn("state_file_id IN ('SF1')", seen[0])
        self.assertNotIn("external_id IN", seen[0])
        self.assertEqual(people[0]["previous_last_names"], ["SMITH", "Jones"])  # Smith once, the voter file's


class ProfilePlanTests(unittest.TestCase):
    PERSON = {"full_name": "Ann Lee", "city": "Evanston", "state": "IL"}

    def test_depth_sets_the_searches_per_voter_and_every_query_carries_the_city(self):
        for depth, cost in (("quick", 3), ("standard", 4), ("deep", 12)):
            plan = queryplan.profile_plan(self.PERSON, None, depth)
            self.assertEqual(queryplan.estimate_cost(plan), cost, depth)
            self.assertEqual(queryplan.per_person_cost(depth), cost)
            self.assertTrue(all("Evanston" in spec["q"] for _, spec in plan), plan)
        deep = dict(queryplan.profile_plan(self.PERSON, None, "deep"))
        for platform in ("facebook", "instagram", "x_twitter", "tiktok", "linkedin", "nextdoor"):
            self.assertIn(f"platform_{platform}", deep)
        married = {**self.PERSON, "first_name": "Ann", "previous_last_names": ["Smith"]}
        for depth in ("quick", "standard", "deep"):
            extra = queryplan.estimate_cost(queryplan.profile_plan(married, None, depth)) - queryplan.per_person_cost(depth)
            self.assertEqual(extra, queryplan.previous_name_cost(depth), depth)
        prev = dict(queryplan.profile_plan(married, None, "standard"))
        x = queryplan.EXCLUDE
        self.assertEqual(prev["identity_prev_Smith"]["q"], f'"Ann Smith" "Evanston" IL {x}')
        self.assertIn('"Ann Smith" Evanston (site:facebook.com', prev["platform_social_prev_Smith"]["q"])
        plan = queryplan.profile_plan(self.PERSON, ["obituary", "church"], "quick")
        self.assertEqual(queryplan.estimate_cost(plan), 5)
        self.assertEqual(dict(plan)["term_obituary"]["q"], f'"Ann Lee" "Evanston" IL obituary {x}')
        county_only = {"full_name": "Ann Lee", "first_name": "Ann", "county": "COOK", "state": "IL",
                       "previous_last_names": ["Smith"]}
        plan = dict(queryplan.profile_plan(county_only, None, "quick"))
        self.assertEqual(plan["identity"]["q"], f'"Ann Lee" "COOK County" IL {x}')  # no city: the county
        self.assertEqual(plan["identity_prev_Smith"]["q"], f'"Ann Smith" "COOK County" IL {x}')

    def test_place_bound_searches_carry_a_retry_without_the_place(self):
        x = queryplan.EXCLUDE
        plan = dict(queryplan.profile_plan({**self.PERSON, "first_name": "Ann", "previous_last_names": ["Smith"]},
                                           ["obituary"], "standard"))
        self.assertEqual(plan["identity"]["fallback"], f'"Ann Lee" {x}')
        self.assertEqual(plan["platform_social"]["fallback"], queryplan.SOCIAL.format(name="Ann Lee", city="")
                         .replace("  ", " "))
        self.assertEqual(plan["platform_linkedin"]["fallback"], 'site:linkedin.com/in "Ann Lee"')
        self.assertEqual(plan["identity_prev_Smith"]["fallback"], f'"Ann Smith" {x}')
        for label in ("news", "term_obituary"):  # news and extra terms keep the place, with no retry
            self.assertNotIn("fallback", plan[label])
        no_place = dict(queryplan.profile_plan({"full_name": "Ann Lee", "state": "IL"}, None, "standard"))
        self.assertFalse(any("fallback" in spec for spec in no_place.values()))
        self.assertTrue(set(queryplan.EXCLUDED_SITES) <= set(webhits.PEOPLE_SEARCH))
        self.assertNotIn("-site:", plan["platform_social"]["q"])  # site: searches need no exclusions


NORA = {"first_name": "Nora", "last_name": "Quill", "full_name": "Nora Quill", "city": "PALATINE", "county": "COOK",
        "zip": "60067", "state": "IL", "birth_year": "1997", "age": "29", "previous_last_names": ["BRANDT"]}


def organize(results, person=NORA, household=None, label="identity", engine="google", records_=None):
    profile = {"person": person, "household": household or {}, "records": records_ or {}}
    return webhits.organize([(label, {"engine": engine, "q": "q"})], {label: {"results": results}}, profile)


def page(title, snippet="", url=None, date=None):
    return {"title": title, "snippet": snippet, "url": url or f"https://example.org/{abs(hash(title))}",
            "date": date}


class WebHitsTests(unittest.TestCase):
    """What the searches found, kept only when it is about the voter, grouped by where it lives."""

    def kept(self, web):
        return [h["title"] for h in webhits.all_hits(web)]

    def test_people_search_sites_and_other_people_are_left_out(self):
        web = organize([
            page("Nora Quill, Palatine IL", url="https://www.whitepages.com/name/Nora-Quill"),
            page("Nora Quill in Palatine", url="https://m.fastpeoplesearch.com/nora-quill_id_1"),
            page("Michael Quill | Palatine", "Michael Quill of Palatine, IL"),
            page("Nora Smith & Bo Quill wedding"),
            page("Coaching staff", "Nora Quill nquill@d1.example Track, Palatine IL 60067"),
            page("NORA QUILL'S bakery opens"),
            page("Nora J. Quill named principal"),
            page("Staff list", "Quill, Nora - Science"),
            page("Profile", url="https://example.org/people/nora-quill-29"),
            page("Nora O'Quill"),
        ])
        self.assertEqual(web["removed"], {"people_search": 2, "other_people": 3, "age_does_not_fit": 0})
        self.assertEqual(self.kept(web), ["Coaching staff", "NORA QUILL'S bakery opens",
                                          "Nora J. Quill named principal", "Staff list", "Profile"])
        self.assertEqual([h["match"] for h in web["pages"]], ["likely", "same name", "same name", "same name",
                                                              "same name"])

    def test_an_apostrophe_or_space_in_the_last_name_still_matches(self):
        person = {**NORA, "last_name": "ODONNELL", "full_name": "Nora Odonnell", "previous_last_names": []}
        web = organize([page("Nora O'Donnell (@noraod)", url="https://www.instagram.com/noraod/"),
                        page("Coach list", "Nora O Donnell, Track"), page("Nora ODonnell's art show"),
                        page("Patrick O'Donnell in Palatine")], person=person)
        self.assertEqual(len(webhits.all_hits(web)), 3)
        self.assertEqual(web["removed"]["other_people"], 1)

    def test_an_age_next_to_the_name_rules_a_namesake_out(self):
        web = organize([
            page("Nora Quill, age 55, Palatine"),                                   # older than she is today
            page("Nora Quill, 30, of Palatine", date="Mar 1, 2020"),                # she was 23 then
            page("Nora Quill (born 1961)"),
            page("Nora Quill was born in May of 1961 in Ohio"),
            page("Nora Quill, 12, wins the spelling bee", date="2009"),             # she was 12 then
            page("Nora Quill, 25, of Palatine"),                                    # undated: could be old
            page("Nora Quill spoke at the 125-year-old church"),                    # not her age
            page("Nora Quill 12th district results", date="2020"),
            page("Nora Quill (b. 1997) joins the board"),
        ])
        self.assertEqual(web["removed"]["age_does_not_fit"], 4)
        self.assertEqual(len(webhits.all_hits(web)), 5)
        self.assertIsNone(webhits.age_conflict("nora quill, age 55", webhits._name_pattern("nora", "quill"),
                                               None, None))  # no birth year: nothing to compare

    def test_social_media_is_grouped_by_platform_with_accounts_first(self):
        web = organize([
            page("Bake sale", "Thanks to Nora Quill!", url="https://www.facebook.com/groups/palatinebakers/posts/9"),
            page("Nora Quill (@noraq) • Instagram photos", url="https://www.instagram.com/noraq/"),
            page("Nora Quill - Palatine, Illinois", url="https://www.facebook.com/nora.quill.5"),
            page("Nora Quill on X", "Nora Quill: big win today", url="https://x.com/noraq/status/1"),
            page("Nora Quill (@noraq.art) | TikTok", url="https://www.tiktok.com/@noraq.art"),
            page("Nora Quill - Teacher - Maple Schools | LinkedIn", "Palatine, Illinois",
                 url="https://www.linkedin.com/in/nora-quill-1a2b"),
            page("Nora Quill reel", url="https://www.instagram.com/reel/abc/"),
            page("Our team", "Nora Quill, teacher", url="https://www.facebook.com/MapleSchools/"),
        ])
        social = web["social"]
        self.assertEqual(list(social), ["Facebook", "Instagram", "X / Twitter", "TikTok", "LinkedIn"])
        # the account first; a group post and an organisation's page only mention her
        self.assertEqual([(h["kind"], h.get("handle"), h["match"]) for h in social["Facebook"]],
                         [("profile", "nora.quill.5", "likely"), ("mention", None, "same name"),
                          ("mention", None, "same name")])
        self.assertEqual([(h["kind"], h.get("handle")) for h in social["Instagram"]],
                         [("profile", "@noraq"), ("mention", None)])
        self.assertEqual(social["X / Twitter"][0]["kind"], "mention")  # a post, not the account
        self.assertEqual(social["TikTok"][0]["handle"], "@noraq.art")
        self.assertEqual(social["LinkedIn"][0]["handle"], "nora-quill-1a2b")
        self.assertEqual((web["news"], web["pages"]), ([], []))

    def test_a_page_found_by_several_searches_is_listed_once(self):
        url = "https://www.registry.example/nora-brandt-and-sam-quill/42"
        profile = {"person": NORA, "household": {}}
        web = webhits.organize([], {"identity_prev_BRANDT": {"results": [page("Nora Brandt & Sam Quill registry",
                                                                              url=url)]},
                                    "term_x": {"results": [page("Nora Brandt & Sam Quill - Liste", url=url + "?lang=fr")]}},
                               profile)
        (hit,) = webhits.all_hits(web)
        self.assertEqual((hit["found_by"], hit["as"]), (["identity_prev_BRANDT", "term_x"], "Brandt"))

    def test_a_co_resident_with_the_same_name_marks_those_pages(self):
        household = {"co_residents": [{"name": "Nora Brandt", "surname_display": "Brandt", "age": "54"},
                                      {"name": "Sam Brandt", "surname_display": "Brandt", "age": "24"}]}
        web = organize([page("Nora Brandt, library trustee", "Palatine Township"),
                        page("Nora Brandt & Sam Quill wedding registry", "Palatine, IL"),
                        page("Nora Quill coaching staff", "Palatine")], household=household)
        board, wedding, coach = (next(h for h in web["pages"] if h["title"].startswith(t))
                                 for t in ("Nora Brandt, library", "Nora Brandt &", "Nora Quill"))
        self.assertEqual(board["warning"], "Nora Brandt (54) also lives at this address and has this name, "
                                           "so this page may be about them")
        self.assertEqual(board["match"], "same name")  # the place can't tell them apart
        self.assertNotIn("warning", wedding)  # it gives her current last name too
        self.assertEqual((wedding["match"], coach["match"]), ("likely", "likely"))
        self.assertEqual(web["pages"][-1], board)  # listed last

    def test_a_profile_saved_before_this_is_organized_when_read(self):
        old = {"person": NORA, "web": {
            "news": {"error": "Google News hasn't returned any results for this query.", "results": []},
            "platform_social": {"results": [page("Nora Quill (@noraq)", url="https://www.instagram.com/noraq/"),
                                            page("x", url="https://www.spokeo.com/Nora-Quill")]},
            "identity": {"error": "HTTP Error 429", "results": []}}}
        web = webhits.section(old)
        self.assertEqual(list(web["social"]), ["Instagram"])
        self.assertEqual(web["removed"]["people_search"], 1)
        self.assertEqual([s.get("error") for s in web["searches"]], [None, None, "HTTP Error 429"])
        row = report.summary_row(old)
        self.assertEqual((row["likely_theirs"], row["same_name_only"]), (0, 1))
        self.assertIn("**1 search(es) FAILED** (Web)", report.render(old))


class SearchRetryTests(unittest.TestCase):
    """A search with the voter's place that finds nothing about them runs again without it."""

    def test_the_retry_runs_only_when_nothing_names_them(self):
        calls = []

        def google(q, pages=1, **_):
            calls.append(q)
            if q == "with place":
                return {"results": [page("Patrick Quill of Palatine")]}
            if q == "found":
                return {"results": [page("Nora Quill of Palatine")]}
            if q == "broken":
                return {"error": "HTTP Error 429", "results": []}
            return {"results": [page("Nora Quill (@noraq)", url="https://www.instagram.com/noraq/")]}
        plan = [("a", {"engine": "google", "q": "with place", "fallback": "without"}),
                ("b", {"engine": "google", "q": "found", "fallback": "never"}),
                ("c", {"engine": "google", "q": "broken", "fallback": "never"}),
                ("d", {"engine": "google", "q": "with place"})]
        profile = {"person": NORA}
        with patch.object(serpapi, "google", google):
            raw = profiler.run_plan(plan, delay=0, profile=profile)
        self.assertEqual(calls, ["with place", "without", "found", "broken", "with place"])
        self.assertEqual((raw["a"]["query"], raw["a"]["fallback"], len(raw["a"]["results"])),
                         ("with place", "without", 2))
        self.assertNotIn("fallback", raw["b"])
        profile["web"] = webhits.organize(plan, raw, profile)
        self.assertEqual(profiler.searches_run(profile, 4), 5)
        self.assertEqual(list(profile["web"]["social"]), ["Instagram"])

    def test_serpapi_never_returns_another_querys_results(self):
        seen = []

        def search(engine, use_cache=True, **params):
            seen.append(params)
            if params["q"] == "corrected":
                return {"search_information": {"organic_results_state": "Showing results for (fixed spelling)"},
                        "organic_results": [{"link": "https://example.org/marcia", "title": "Marcia Quill"}]}, {}
            if params["q"] == "empty":
                return {"error": "Google hasn't returned any results for this query."}, {}
            return {"search_information": {"organic_results_state": "Results for exact spelling"},
                    "organic_results": [{"link": "https://example.org/nora", "title": "Nora Quill"}]}, {}
        with patch.object(serpapi, "search", search):
            corrected = serpapi.google("corrected")
            empty = serpapi.google("empty")
            fine = serpapi.google("fine")
        self.assertEqual(corrected["results"], [])
        self.assertIn("fixed spelling", corrected["note"])
        self.assertEqual(empty, {"results": []})  # an empty page isn't a failed search
        self.assertEqual([r["title"] for r in fine["results"]], ["Nora Quill"])
        self.assertTrue(all(p["nfpr"] == 1 for p in seen))


class HouseholdTests(unittest.TestCase):
    def test_co_residents_are_labelled_by_generation_not_as_partners(self):
        me = {"voter_id": "1", "address": "1 Elm St", "age": "29", "last_name": "Quill", "full_name": "Nora Quill"}
        others = [{"voter_id": str(i), "address": "1 ELM STREET", "age": age, "last_name": "Brandt",
                   "full_name": f"X{i} Brandt"} for i, age in ((2, "54"), (3, "24"), (4, "8"), (5, ""))]
        got = {c["voter_id"]: c["classification"] for c in household.co_residents(me, [me, *others])["matches"]}
        self.assertEqual(got, {"2": "older_generation", "3": "same_generation", "4": "younger_generation",
                               "5": "co_resident"})


class WikidataBirthYearTests(unittest.TestCase):
    """A Wikidata name search returns famous namesakes first: only the voter's birth year confirms one."""

    def setUp(self):
        import urllib.parse

        def get(url):
            q = {k: v[0] for k, v in urllib.parse.parse_qs(urllib.parse.urlparse(url).query).items()}
            if q["action"] == "wbsearchentities":
                return {"search": [{"id": "Q1", "label": "Ann Lee", "description": "American politician"},
                                   {"id": "Q2", "label": "Ann Lee", "description": "American chef"}]}
            if q["props"] == "claims":
                return {"entities": {
                    "Q1": {"claims": {"P569": [{"mainsnak": {"datavalue": {"value": {"time": "+1950-02-01T00:00:00Z"}}}}]}},
                    "Q2": {"claims": {"P569": [{"mainsnak": {"datavalue": {"value": {"time": "+1970-06-01T00:00:00Z"}}}}]}}}}
            qid = q["ids"]
            return {"entities": {qid: {"claims": {}, "labels": {"en": {"value": "Ann Lee"}},
                                       "descriptions": {"en": {"value": "American chef"}}, "sitelinks": {}}}}
        patcher = patch.object(records, "_get", get)
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_only_the_entry_born_the_voters_year_is_accepted(self):
        got = records.voter_profile("Ann Lee", 1970)
        self.assertEqual((got["status"], got["entity"]["qid"]), ("matched", "Q2"))
        self.assertEqual(records.voter_profile("Ann Lee", 1990)["status"], "no_match")
        self.assertEqual(records.voter_profile("Ann Lee", None)["status"], "no_match")


def fake_google(q, pages=1, **_):
    name = q.split('"')[1]
    if name == "Ann Lee":
        return {"results": [{"url": "https://www.cookcountyil.gov/board", "title": "Ann Lee, Supervisor",
                             "snippet": "Supervisor Ann Lee of the 5th District"}]}
    return {"results": [{"url": "https://www.whitepages.com/x", "title": "Bo Ray", "snippet": "Bo Ray, 50"}]}


class JobTests(unittest.TestCase):
    """Whole jobs, in-process, with the web and the cluster faked."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="voter-profiler-")
        self.addCleanup(self.tmp.cleanup)
        self.dir = Path(self.tmp.name)
        self.addCleanup(jurisdiction.configure, "WI", "Milwaukee")
        self.calls = []
        for target, value in ((serpapi, "google"), (serpapi, "account"), (serpapi, "stats")):
            patcher = patch.object(target, value, {
                "google": lambda q, pages=1, **kw: (self.calls.append(q), fake_google(q))[1],
                "account": lambda: {"plan_name": "test", "total_searches_left": 99},
                "stats": lambda: {"cache_hits": 0}}[value])
            patcher.start()
            self.addCleanup(patcher.stop)
        patcher = patch.object(tavily, "available", lambda: False)
        patcher.start()
        self.addCleanup(patcher.stop)
        env = patch.dict(os.environ, {"VOTER_PROFILER_NO_UPLOAD": "1"})
        env.start()
        self.addCleanup(env.stop)
        self.queries = []

    def fake_cluster(self, rows_for, previous=()):
        """rows_for answers voter-file queries; `previous` answers the earlier-names table
        (rows, or an exception to raise as if the table were missing)."""
        self.prev_queries = []

        def query(sql):
            if previous_names.TABLE in sql:
                self.prev_queries.append(sql)
                if isinstance(previous, Exception):
                    raise previous
                return list(previous)
            self.queries.append(sql)
            return rows_for(sql)
        cluster._query_override = query
        self.addCleanup(setattr, cluster, "_query_override", None)

    def make_job(self, kind, content, **spec):
        job_dir = self.dir / f"job-{kind}"
        job_dir.mkdir(exist_ok=True)
        upload = self.dir / "people.csv"
        upload.write_text(content, encoding="utf-8")
        (job_dir / "job.json").write_text(json.dumps({
            "id": f"job-{kind}", "kind": kind, "chat_id": "c", "chat_folder": "s", "input": str(upload),
            "input_name": "people.csv", "state": "IL", "county": "Cook", "options": {"delay": 0}, **spec}),
            encoding="utf-8")
        return job_dir

    def test_a_screening_job_delivers_one_row_per_name_and_resumes(self):
        self.fake_cluster(lambda sql: [voter("ANN", "LEE", "SF1", "LALIL1"), voter("BO", "RAY", "SF3", "LALIL3")])
        job_dir = self.make_job("screen", ROSTER, title="Cook County board")
        self.assertEqual(jobmod.main(job_dir), 0)
        status = json.loads((job_dir / "status.json").read_text(encoding="utf-8"))
        self.assertEqual((status["state"], status["done"], status["total"]), ("done", 2, 2))
        self.assertEqual(status["outputs"], ["people_screened.csv", "people_screening_report.md",
                                             "people_evidence.json"])
        rows = list(csv.DictReader(open(job_dir / "out" / "people_screened.csv", encoding="utf-8")))
        self.assertEqual([(r["first"], r["web_verdict"], r["voter_state_file_id"], r["voter_external_id"])
                          for r in rows], [("Ann", "confirmed_official", "SF1", "LALIL1"),
                                           ("Bo M.", "no_signal", "SF3", "LALIL3")])
        self.assertIn('"Ann Lee" "Cook County"', self.calls)
        report = (job_dir / "out" / "people_screening_report.md").read_text(encoding="utf-8")
        self.assertIn("# Cook County board — Cook County, IL", report)
        self.assertIn("2 of 2 people screened", report)
        self.assertEqual(len(self.queries), 1)  # one cluster query for the whole roster
        before = len(self.calls)
        self.assertEqual(jobmod.main(job_dir), 0)  # a rerun resumes: nobody is searched again
        self.assertEqual(len(self.calls), before)
        spec = json.loads((job_dir / "job.json").read_text(encoding="utf-8"))
        spec["options"]["only_verdicts"] = ["no_signal"]  # re-attack just the unresolved
        (job_dir / "job.json").write_text(json.dumps(spec), encoding="utf-8")
        jobmod.main(job_dir)
        self.assertTrue(all("Bo" in q for q in self.calls[before:]) and len(self.calls) > before)

    def test_screening_matches_list_earlier_last_names(self):
        self.fake_cluster(lambda sql: [voter("ANN", "LEE", "SF1", "LALIL1"), voter("BO", "RAY", "SF3", "LALIL3")],
                          previous=[{"external_id": "LALIL1", "previous_last_name": "SMITH",
                                     "first_seen": "2024-09-23", "last_seen": "2025-03-10"}])
        job_dir = self.make_job("screen", ROSTER)
        self.assertEqual(jobmod.main(job_dir), 0)
        self.assertIn("IN ('LALIL1', 'LALIL3')", self.prev_queries[0])
        rows = list(csv.DictReader(open(job_dir / "out" / "people_screened.csv", encoding="utf-8")))
        self.assertEqual([(r["first"], r["voter_previous_last_names"]) for r in rows], [("Ann", "SMITH"), ("Bo M.", "")])

    def test_a_failed_voter_match_still_delivers_the_web_results(self):
        def broken(sql):
            raise RuntimeError("PERMISSION_DENIED on vcs_gold")
        self.fake_cluster(broken)
        job_dir = self.make_job("screen", ROSTER)
        self.assertEqual(jobmod.main(job_dir), 0)
        status = json.loads((job_dir / "status.json").read_text(encoding="utf-8"))
        self.assertIn("PERMISSION_DENIED", status["result"]["warning"])
        report = (job_dir / "out" / "people_screening_report.md").read_text(encoding="utf-8")
        self.assertIn("voter-file match failed", report)

    def test_a_job_that_cannot_use_databricks_stops_before_any_search(self):
        os.environ.pop("VOTER_PROFILER_NO_UPLOAD")  # restored by setUp's patch.dict

        def unusable():
            raise ModuleNotFoundError("No module named 'httpx'")
        with patch.object(cluster, "executor", unusable):
            job_dir = self.make_job("screen", ROSTER)
            self.assertEqual(jobmod.main(job_dir), 1)
        status = json.loads((job_dir / "status.json").read_text(encoding="utf-8"))
        self.assertEqual(status["state"], "failed")
        self.assertIn("No module named 'httpx'", status["error"])
        self.assertIn("nothing was searched", status["error"])
        self.assertEqual(self.calls, [])  # no SerpApi credit spent

    def test_a_bad_roster_fails_with_a_reason(self):
        job_dir = self.make_job("screen", "Zip,Count\n60601,3\n")
        self.assertEqual(jobmod.main(job_dir), 1)
        status = json.loads((job_dir / "status.json").read_text(encoding="utf-8"))
        self.assertEqual(status["state"], "failed")
        self.assertIn("no names found", status["error"])

    def fake_profile_sources(self):
        """GDELT, Wikidata, Google News and YouTube, faked; Google itself is faked in setUp."""
        self.wikidata, self.news_queries = [], []
        fakes = (
            (gdelt, "articles", lambda *a, **k: {"articles": [], "stats": {"count": 0, "unique_domains": 0,
                                                                              "per_query": {"q": 0}}}),
            (gdelt, "timeline", lambda *a, **k: {"series": []}),
            (gdelt, "tone_distribution", lambda *a, **k: {}),
            (records, "voter_profile", lambda name, year: (self.wikidata.append((name, year)),
                                                           {"status": "no_match", "detail": {}})[1]),
            (serpapi, "google_news", lambda q, pages=1, **k: (self.news_queries.append(q), {"results": [
                {"url": "https://news.example/bake-off", "title": "Ann Lee wins the bake-off",
                 "snippet": "Chicago resident Ann Lee took first place"}]})[1]),
            (serpapi, "youtube", lambda q, **k: {"results": []}),
        )
        for target, name, fake in fakes:
            patcher = patch.object(target, name, fake)
            patcher.start()
            self.addCleanup(patcher.stop)

    def test_dossiers_profile_every_voter_with_news_and_social_media(self):
        target = voter("ANN", "LEE", "SF1", "LALIL1", address="1 MAIN ST")
        partner = voter("JO", "KIM", "SF9", "LALIL9", address="1 MAIN ST", born="1972-03-03")

        def rows_for(sql):
            return [target] if "IN (" in sql else [target, partner]
        self.fake_cluster(rows_for)
        self.fake_profile_sources()

        def google(q, pages=1, **_):
            self.calls.append(q)
            if "site:facebook.com" in q:
                return {"results": [
                    {"url": "https://www.facebook.com/ann.lee.4521", "title": "Ann Lee - Chicago, Illinois",
                     "snippet": "Ann Lee lives in Chicago, Illinois. Works at the Field Museum."},
                    {"url": "https://www.instagram.com/annlee_atx", "title": "Ann Lee (@annlee_atx)",
                     "snippet": "Ann Lee. Austin, Texas. Coffee and dogs."},
                    {"url": "https://www.facebook.com/groups/chicagobakers/posts/123", "title": "Bake-off winners",
                     "snippet": "Congratulations to Ann Lee of Chicago!"}]}
            if q.startswith('"ANN LEE" "CHICAGO"'):
                return {"results": [
                    {"url": "https://www.whitepages.com/name/Ann-Lee/Chicago-IL", "title": "Ann Lee, Chicago",
                     "snippet": "Ann Lee, age 55"},
                    {"url": "https://obits.example/joan-lee", "title": "Joan Lee obituary - Chicago",
                     "snippet": "Joan Lee of Chicago, beloved mother"},
                    {"url": "https://news.example/old-lee", "title": "Ann Lee, 81, of Chicago, honored",
                     "snippet": "A lifelong Chicago resident."}]}
            if q.startswith('site:linkedin.com/in "ANN LEE"') and "CHICAGO" not in q:  # the retry
                return {"results": [{"url": "https://www.linkedin.com/in/ann-lee-77", "title": "Ann Lee - Field Museum",
                                     "snippet": "Chicago, Illinois. Collections manager."}]}
            return {"results": []}
        with patch.object(serpapi, "google", google):
            job_dir = self.make_job("dossier", "first,last,voter_state_file_id\nAnn,Lee,SF1\n")
            self.assertEqual(jobmod.main(job_dir), 0)
        self.assertIn("state_file_id IN ('SF1')", self.queries[0])
        self.assertIn("`registered_address.address1` = '1 MAIN ST'", self.queries[1])
        # standard depth: identity, one social search across the platforms, LinkedIn; plus Google News.
        # The web and LinkedIn searches found nothing about her with her city, so each ran again without it.
        with_city = [q for q in self.calls if "CHICAGO" in q]
        self.assertEqual(len(with_city), 3)
        self.assertTrue(all("CHICAGO" in q for q in self.news_queries))
        self.assertEqual([q for q in self.calls if "CHICAGO" not in q],
                         [f'"ANN LEE" {queryplan.EXCLUDE}', 'site:linkedin.com/in "ANN LEE"'])
        self.assertIn("-site:whitepages.com", with_city[0])
        self.assertEqual(self.wikidata, [("ANN LEE", 1970)])  # birth year from the voter file
        out = job_dir / "out"
        (row,) = list(csv.DictReader(open(out / "people_dossier_summary.csv", encoding="utf-8")))
        self.assertEqual((row["state_file_id"], row["external_id"], row["co_residents"]), ("SF1", "LALIL1", "1"))
        # theirs: the Facebook account, the bakers' post, LinkedIn and the news story; same name: Instagram
        self.assertEqual((row["likely_theirs"], row["same_name_only"]), ("4", "1"))
        self.assertEqual(row["social_profiles"].split(" | "), [
            "https://www.facebook.com/ann.lee.4521", "https://www.linkedin.com/in/ann-lee-77",
            "https://www.facebook.com/groups/chicagobakers/posts/123"])  # accounts first
        self.assertIn("https://news.example/bake-off", row["top_links"])
        self.assertNotIn("mode", row)
        saved = (out / "dossiers" / "LALIL1.json").read_text(encoding="utf-8")
        for gone in ("whitepages.com/name", "joan-lee", "old-lee"):  # people search, another Lee, a namesake of 81
            self.assertNotIn(gone, saved)
        dossier = (out / "dossiers" / "LALIL1.md").read_text(encoding="utf-8")
        self.assertIn("Left out: 1 people-search page(s), 1 page(s) about other people, "
                      "1 page(s) giving an age that doesn't fit.", dossier)
        facebook = dossier[dossier.index("**Facebook**"):dossier.index("**Instagram**")]
        self.assertIn("- Accounts:\n  - [likely theirs] **ann.lee.4521** [Ann Lee - Chicago, Illinois]", facebook)
        self.assertIn("- Posts and pages that mention them:\n  - [likely theirs] [Bake-off winners]", facebook)
        self.assertIn("[same name] **@annlee_atx** [Ann Lee (@annlee_atx)]", dossier)
        self.assertIn("[likely theirs] **ann-lee-77** [Ann Lee - Field Museum]", dossier)
        self.assertIn("_Searched, nothing found: X / Twitter, TikTok, Nextdoor._", dossier)
        self.assertIn('then without the place: `site:linkedin.com/in "ANN LEE"`', dossier)
        self.assertIn("| JO KIM | 54 |", dossier)
        self.assertIn("same generation: different surname, 2y gap", dossier)
        self.assertNotIn("private mode", dossier.lower())
        names = zipfile.ZipFile(out / "people_dossiers.zip").namelist()
        self.assertEqual(sorted(names), ["LALIL1.json", "LALIL1.md"])
        status = json.loads((job_dir / "status.json").read_text(encoding="utf-8"))
        self.assertEqual((status["result"]["depth"], status["result"]["searches"]), ("standard", 6))  # 4 + 2 retries

    def test_dossiers_search_under_an_earlier_last_name_too(self):
        self.fake_cluster(lambda sql: [voter("ANN", "LEE", "SF1", "LALIL1")],
                          previous=[{"external_id": "LALIL1", "previous_last_name": "SMITH",
                                     "first_seen": "2024-09-23", "last_seen": "2025-03-10"}])
        self.fake_profile_sources()

        def google(q, pages=1, **_):
            self.calls.append(q)
            if '"ANN SMITH" CHICAGO (site:facebook.com' in q:
                return {"results": [{"url": "https://www.facebook.com/ann.smith.77", "title": "Ann Smith - Chicago",
                                     "snippet": "Ann Smith lives in Chicago, Illinois."}]}
            return {"results": []}
        with patch.object(serpapi, "google", google):
            job_dir = self.make_job("dossier", "first,last,voter_state_file_id\nAnn,Lee,SF1\n")
            self.assertEqual(jobmod.main(job_dir), 0)
        self.assertSearched('"ANN SMITH" "CHICAGO" IL')  # web under the earlier name
        # identity, social, LinkedIn + identity and social as Smith; all but the last found nothing
        # about her with her city, so they ran again without it
        self.assertEqual(len(self.calls), 9)
        out = job_dir / "out"
        (row,) = list(csv.DictReader(open(out / "people_dossier_summary.csv", encoding="utf-8")))
        self.assertEqual((row["previous_last_names"], row["likely_theirs"]), ("SMITH", "2"))
        self.assertIn("https://www.facebook.com/ann.smith.77", row["social_profiles"])
        dossier = (out / "dossiers" / "LALIL1.md").read_text(encoding="utf-8")
        self.assertIn("**Earlier last name:** SMITH (in the voter file 2024-09-23 to 2025-03-10)", dossier)
        self.assertIn("2 page(s) name ANN LEE or Ann Smith.", dossier)
        self.assertIn("**Facebook**\n- Accounts:\n  - [likely theirs · as Smith] **ann.smith.77** [Ann Smith - Chicago]",
                      dossier)
        self.assertIn("| Social media, as Smith |", dossier)

    def test_dossiers_still_deliver_when_the_earlier_names_table_is_missing(self):
        self.fake_cluster(lambda sql: [voter("ANN", "LEE", "SF1", "LALIL1")],
                          previous=RuntimeError("TABLE_OR_VIEW_NOT_FOUND vcs_previous_names"))
        self.fake_profile_sources()
        job_dir = self.make_job("dossier", "first,last,voter_state_file_id\nAnn,Lee,SF1\n")
        self.assertEqual(jobmod.main(job_dir), 0)
        status = json.loads((job_dir / "status.json").read_text(encoding="utf-8"))
        self.assertIn("earlier last names not looked up: TABLE_OR_VIEW_NOT_FOUND", status["result"]["warning"])
        # no searches under earlier names: the three searches, each again without the city
        self.assertEqual(len(self.calls), 6)
        self.assertTrue(all('"ANN LEE"' in q for q in self.calls))

    def assertSearched(self, start):
        """A web search ran for this name and place (the people-search exclusions follow it)."""
        self.assertTrue(any(q == start or q.startswith(start + " -site:") for q in self.calls), (start, self.calls))

    def summary(self, job_dir):
        return list(csv.DictReader(open(job_dir / "out" / "people_dossier_summary.csv", encoding="utf-8")))

    def test_a_name_list_is_matched_to_the_voter_file_and_searched_under_the_earlier_name(self):
        # Names and a city, no ids. This used to be read as an L2 export without ids, so
        # the dossier lost the voter, the city and the maiden name.
        self.fake_cluster(lambda sql: [nora()], previous=BRANDT)
        self.fake_profile_sources()
        job_dir = self.make_job("dossier", "First Name,Last Name,City\nNora,Quill,Geneva\n")
        self.assertEqual(jobmod.main(job_dir), 0)
        self.assertIn("('QUILL', 'NORA')", self.queries[0])  # the screening matcher, by name
        self.assertIn("external_id IN ('LALIL268')", self.queries[1])  # then the voter's full row
        (row,) = self.summary(job_dir)
        self.assertEqual((row["state_file_id"], row["external_id"], row["city"], row["county"]),
                         ("SF268", "LALIL268", "PALATINE", "COOK"))
        self.assertEqual((row["previous_last_names"], row["voter_match"]), ("BRANDT", "by name (unique), confirmed"))
        self.assertSearched('"Nora Quill" "PALATINE" IL')
        self.assertSearched('"Nora BRANDT" "PALATINE" IL')  # and under the maiden name
        self.assertEqual(self.wikidata, [("Nora Quill", 1997)])  # birth year from the voter file
        dossier = (job_dir / "out" / "dossiers" / "LALIL268.md").read_text(encoding="utf-8")
        self.assertIn("**Earlier last name:** BRANDT (in the voter file 2024-09-23 to 2026-02-09)", dossier)
        self.assertIn("the upload says Geneva, the voter file says PALATINE", dossier)

    def test_a_screening_result_is_taken_as_already_matched(self):
        screened = ("last,first,match_confidence,voter_state_file_id,voter_external_id,voter_previous_last_names,"
                    "voter_birthdate,voter_city,voter_zip,voter_county\n"
                    "Quill,Nora,unique,SF268,LALIL268,BRANDT,1997-02-19,PALATINE,60067,COOK\n")
        self.fake_cluster(lambda sql: [])  # not even in today's voter file: the screening's columns carry it
        self.fake_profile_sources()
        job_dir = self.make_job("dossier", screened)
        self.assertEqual(jobmod.main(job_dir), 0)
        self.assertFalse(any("WITH roster" in q for q in self.queries))  # never re-matched by name
        (row,) = self.summary(job_dir)
        self.assertEqual((row["state_file_id"], row["external_id"], row["city"], row["previous_last_names"]),
                         ("SF268", "LALIL268", "PALATINE", "BRANDT"))
        self.assertEqual(row["voter_match"], "by id, confirmed")
        self.assertEqual(self.wikidata, [("Nora Quill", 1997)])  # birth year from voter_birthdate
        self.assertSearched('"Nora BRANDT" "PALATINE" IL')
        dossier = (job_dir / "out" / "dossiers" / "LALIL268.md").read_text(encoding="utf-8")
        self.assertIn("**Earlier last name:** BRANDT (from the uploaded list)", dossier)

    def test_a_voter_without_a_birthdate_keeps_the_id_and_the_earlier_name_search(self):
        rows = [nora(birthdate=None), {**voter("Jo", "Park", "SF8", "LALIL8", born=None), "city": "EVANSTON"}]
        hale = [{"external_id": "LALIL8", "state_file_id": "SF8", "previous_last_name": "HALE",
                 "first_seen": "2024-09-23", "last_seen": "2025-03-10"}]
        self.fake_cluster(lambda sql: rows, previous=BRANDT + hale)
        self.fake_profile_sources()
        job_dir = self.make_job("dossier", "first,last,state_file_id\nNora,Quill,SF268\nJo,Park,\n")
        self.assertEqual(jobmod.main(job_dir), 0)
        got = {r["external_id"]: r for r in self.summary(job_dir)}
        self.assertEqual([(r["state_file_id"], r["previous_last_names"], r["voter_match"]) for r in got.values()],
                         [("SF268", "BRANDT", "by id, unconfirmed"), ("SF8", "HALE", "by name (unique), unconfirmed")])
        self.assertSearched('"Nora BRANDT" "PALATINE" IL')
        self.assertSearched('"Jo HALE" "EVANSTON" IL')
        status = json.loads((job_dir / "status.json").read_text(encoding="utf-8"))
        self.assertEqual(status["result"]["voter_file"], {"by_id": 1, "by_name": 1, "not_matched": 0, "unconfirmed": 2})
        self.assertIn("Voter-file match unconfirmed", got["LALIL8"]["caveats"])
        self.assertIn("the id is kept", got["LALIL8"]["caveats"])

    def test_a_name_several_voters_share_is_profiled_unmatched(self):
        self.fake_cluster(lambda sql: [{**voter("Eva", "Moss", "SF1", "LALIL1"), "city": "PALATINE"},
                                       {**voter("Eva", "Moss", "SF2", "LALIL2"), "city": "EVANSTON"}])
        self.fake_profile_sources()
        job_dir = self.make_job("dossier", "First Name,Last Name,City\nEva,Moss,Geneva\n")
        self.assertEqual(jobmod.main(job_dir), 0)
        (row,) = self.summary(job_dir)
        self.assertEqual((row["state_file_id"], row["external_id"], row["city"]), ("", "", "Geneva"))
        self.assertEqual(row["voter_match"], "not matched (ambiguous)")
        self.assertEqual(self.prev_queries, [])  # no voter id, so no earlier names
        self.assertSearched('"Eva Moss" "Geneva" IL')
        self.assertIn("Not matched to the voter file", row["caveats"])

    def test_dossiers_from_an_l2_export_get_their_state_file_ids(self):
        self.fake_cluster(lambda sql: [{"external_id": "LALIL7", "state_file_id": "SF7"}])
        l2 = ("L2 Voter ID,First Name,Last Name,Residence Address Line,Residence City,State,Zip\n"
              "LALIL7,Ann,Lee,1 Main St,Chicago,IL,60601\n")
        self.fake_profile_sources()
        job_dir = self.make_job("dossier", l2)
        self.assertEqual(jobmod.main(job_dir), 0)
        self.assertIn("external_id IN ('LALIL7')", self.queries[0])
        rows = list(csv.DictReader(open(job_dir / "out" / "people_dossier_summary.csv", encoding="utf-8")))
        self.assertEqual((rows[0]["state_file_id"], rows[0]["external_id"]), ("SF7", "LALIL7"))


class ClusterBridgeTests(unittest.TestCase):
    """cluster.query and delivery against the fake Databricks workspace: the SQL runs on the
    chatbot's cluster, the rows come back through a Volume file, results go to the chat's files."""

    def test_rows_come_back_through_the_volume_and_results_reach_the_chat(self):
        import re
        from fake_databricks import FakeDatabricks
        from hermes_plugins.surus_databricks import executor as ex_mod

        rows = [voter("ANN", "LEE", "SF1", "LALIL1")]

        def respond(command):
            m = re.search(r"open\('([^']+)', 'w'\)", command)
            if m and "spark.sql(" in command:  # what the cluster would do: run the SQL, write the file
                fake.files[m.group(1)] = json.dumps(rows).encode()
                return {"resultType": "text", "data": "VP_ROWS 1"}
            return {"resultType": "text", "data": "environment ready"}

        fake = FakeDatabricks(respond=respond)
        with tempfile.TemporaryDirectory() as d:
            cluster._executor = ex_mod.ClusterExecutor(fake.client(), "cluster-1", "/Volumes/universal/chatbot/files",
                                                       Path(d) / "contexts.json", poll_s=0, sleep=lambda s: None)
            self.addCleanup(setattr, cluster, "_executor", None)
            got = cluster.query("SELECT 1")
            self.assertEqual(got[0]["state_file_id"], "SF1")
            sql_cmd = next(c for c in fake.executed if "spark.sql(" in c)
            self.assertIn("'SELECT 1'", sql_cmd)
            self.assertIn(".limit(500000)", sql_cmd)
            out = Path(d) / "people_screened.csv"
            out.write_bytes(b"a,b\n1,2\n")
            job = types.SimpleNamespace(spec={"chat_folder": "mercury_abc"})
            with patch.dict(os.environ, {}, clear=False):
                os.environ.pop("VOTER_PROFILER_NO_UPLOAD", None)
                self.assertEqual(jobmod.deliver(job, [out]), ["people_screened.csv"])
            self.assertEqual(fake.files["/Volumes/universal/chatbot/files/chats/mercury_abc/exports/people_screened.csv"],
                             b"a,b\n1,2\n")


class RunnerTests(unittest.TestCase):
    """The agent's tools: find the chat's upload, start a background job, report on it."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="vp-runner-")
        self.addCleanup(self.tmp.cleanup)
        self.mercury = Path(self.tmp.name) / ".mercury"
        store = mc.ChatStore(self.mercury / "chats.sqlite3")
        self.chat_id = mc.new_chat_id()
        store.create(self.chat_id, "a@surusenterprises.com", "staff", "Q")
        upload = self.mercury / "uploads" / self.chat_id / "filers.csv"
        upload.parent.mkdir(parents=True)
        upload.write_text(ROSTER, encoding="utf-8")
        store.add_upload(self.chat_id, name="filers.csv", rows=3, columns=["Last Name"], size=10,
                         volume_path="/Volumes/v/filers.csv", local_path=str(upload))
        env = patch.dict(os.environ, {"MERCURY_DIR": str(self.mercury), "SERPAPI_KEY": "k"})
        env.start()
        self.addCleanup(env.stop)
        for k in ("TAVILY_API_KEY", "FEC_API_KEY"):
            os.environ.pop(k, None)
        self.runner = plugin._voter_profiler_runner()
        self.spawned = []
        self.runner._spawn = lambda d: (self.spawned.append(Path(d)), 4242)[1]
        self.addCleanup(setattr, self.runner, "_spawn", None)

    def run_tool(self, **args):
        return plugin.voter_profiler_run({"kind": "screen", "file": "filers.csv", "state": "IL", "county": "Cook",
                                          **args}, session_id=self.chat_id)

    def test_starting_and_following_a_job(self):
        out = self.run_tool()
        self.assertIn("Started voter-profiler job screen-", out)
        self.assertIn("2 names, Cook County, IL", out)
        self.assertIn("TAVILY_API_KEY is not set", out)
        (job_dir,) = self.spawned
        spec = json.loads((job_dir / "job.json").read_text(encoding="utf-8"))
        self.assertEqual((spec["chat_id"], spec["chat_folder"], spec["state"], spec["county"]),
                         (self.chat_id, self.chat_id, "IL", "Cook"))
        self.assertIn("already running", self.run_tool())  # queued: not started twice
        self.assertEqual(len(self.spawned), 1)
        status = plugin.voter_profiler_status({}, session_id=self.chat_id)
        self.assertIn("queued", status)
        (job_dir / "status.json").write_text(json.dumps({"state": "done", "outputs": ["filers_screened.csv"],
                                                         "total": 2, "done": 2, "heartbeat": 0}), encoding="utf-8")
        self.assertIn("filers_screened.csv", plugin.voter_profiler_status({}, session_id=self.chat_id))
        jobs = mc.profiler_jobs(self.mercury / "voter-profiler" / "jobs", self.chat_id)
        self.assertEqual([(j["state"], j["file"]) for j in jobs], [("done", "filers.csv")])
        self.assertEqual(mc.profiler_jobs(self.mercury / "voter-profiler" / "jobs", "other"), [])
        out = self.run_tool()  # the same request again resumes the same job
        self.assertEqual(self.spawned[-1], job_dir)

    def test_a_dead_job_reads_as_interrupted(self):
        self.run_tool()
        (job_dir,) = self.spawned
        (job_dir / "status.json").write_text(json.dumps({"state": "running", "heartbeat": 1}), encoding="utf-8")
        self.assertIn("interrupted", plugin.voter_profiler_status({}, session_id=self.chat_id))
        self.assertEqual(mc.profiler_jobs(self.mercury / "voter-profiler" / "jobs", self.chat_id)[0]["state"],
                         "interrupted")

    def test_refusals_explain_themselves(self):
        self.assertIn("Uploaded files: filers.csv", self.run_tool(file="other.csv"))
        self.assertIn("state must be IL, WI or MI", self.run_tool(state="OH"))
        self.assertIn("no record in Mercury", plugin.voter_profiler_run(
            {"kind": "screen", "file": "filers.csv", "state": "IL"}, session_id="unknown"))
        os.environ.pop("SERPAPI_KEY")
        self.assertIn("SERPAPI_KEY", self.run_tool())
        self.assertEqual(self.spawned, [])

    def test_the_rules_tool_returns_the_skill_text(self):
        rules = plugin.people_research_rules({})
        self.assertIn("name: people-research", rules)
        self.assertIn("Never attribute allegations on a name match", rules)

    def test_a_dossier_estimate_counts_voters_and_the_depth(self):
        export = Path(self.tmp.name) / "export.csv"
        export.write_text("L2 Voter ID,First Name,Last Name,Residence City,State\n"
                          "LALIL1,Ann,Lee,Chicago,IL\nLALIL2,Bo,Ray,Chicago,IL\n", encoding="utf-8")
        self.assertEqual(self.runner.estimate("dossier", str(export), {"depth": "deep"}), (2, 24, 0))
        self.assertEqual(self.runner.estimate("dossier", str(export), {"depth": "quick", "extra_terms": ["obituary"]}),
                         (2, 8, 0))
        self.assertEqual(self.runner.estimate("dossier", str(export), {"limit": 1}), (1, 4, 0))

    def test_the_job_process_can_import_what_the_gateway_imports(self):
        # Hermes' launcher starts a bare interpreter and adds its packages (httpx...) to
        # sys.path inside the gateway process. The job runs on that same interpreter, so it
        # must be handed the gateway's path or the Databricks client can't be imported.
        site = Path(self.tmp.name) / "gateway-site-packages"
        site.mkdir()
        (site / "vp_gateway_only.py").write_text("VALUE = 'reachable'\n", encoding="utf-8")
        with patch.object(sys, "path", [*sys.path, str(site), ""]):
            env = self.runner._env()
        if os.name == "nt":  # Windows Python can't start without it; Linux doesn't need it
            env["SYSTEMROOT"] = os.environ["SYSTEMROOT"]
        probe = subprocess.run([sys.executable, "-c", "import vp_gateway_only; print(vp_gateway_only.VALUE)"],
                               env=env, cwd=self.tmp.name, capture_output=True, text=True, timeout=120)
        self.assertEqual(probe.stdout.strip(), "reachable", probe.stderr)
        self.assertNotIn("", env["PYTHONPATH"].split(os.pathsep))  # no cwd-relative entries


class TranscriptToolStepTests(unittest.TestCase):
    def test_non_code_tools_show_their_arguments(self):
        messages = [{"role": "user", "content": "Screen it"},
                    {"role": "assistant", "content": "", "tool_calls": [{"id": "t1", "function": {
                        "name": "voter_profiler_run",
                        "arguments": json.dumps({"kind": "screen", "file": "filers.csv", "state": "IL"})}}]},
                    {"role": "tool", "tool_call_id": "t1", "content": "Started voter-profiler job screen-abc"}]
        step = mc.history_view(messages)[0]["steps"][0]
        self.assertEqual((step["tool"], step["code"]), ("voter_profiler_run", ""))
        self.assertIn('"file": "filers.csv"', step["args"])
        live = mc.slim_event("tool.started", {"tool_name": "voter_profiler_status", "args": {"job_id": "x"}})
        self.assertIn('"job_id": "x"', live["args"])


if __name__ == "__main__":
    unittest.main()
