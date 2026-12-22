"""Tests for the full-text reader. The page below is made up but follows the
structure of a real NHS Jobs advert page. Nothing touches the network."""
import tempfile
import unittest
import urllib.error
from pathlib import Path
from unittest import mock

import helpers
import build_dashboard_data as bdd
import classify_rules as cr
import collect_core as cc
import collect_fulltext as ft
import common
import deduplicate as dd
import detect_changes as dc
import normalize

PAGE = """<html><body><h1 id="heading">Clinic Nurse</h1><h2>Job summary</h2>
<p id="job_overview"><p>Join our
clinic. Call Jo on 01234 567890.</p></p>
<h3>Main duties of the job</h3><p id="job_description"><p>You will use an AI
scribe.</p><p>NMC registration as a registered nurse is required.</p></p>
<h3>About us</h3><p id="about_organisation"><p>We are a leader in machine learning.</p></p>
<div><h2>Details</h2><h3>Salary</h3><p id="fixed_salary"> &pound;30.27 an hour </p>
<h3>Band</h3><p>Band 7</p><h3>Contract</h3><p>Bank</p>
<h3>Working pattern</h3><p> Full-time,
   Part-time </p><h3>Reference number</h3><p id="job_reference_number">{ref}</p></div>
<div class="hide-mobile"><h2>Job description</h2><h3>Job responsibilities</h3>
<p id="job_description_large"><p></p><ul><li>Run clinics.</li>{more}<li>Teach
staff.</li></ul></p></div>
<details><p id="job_description_large"><p>MOBILE COPY</p></p></details>
<h2>Person Specification</h2><h3 id="skill_category_1">Qualifications</h3>
<ul><li id="essential_skill_1_criteria_1">Nursing degree</li></ul>
<ul><li id="desirable_skill_1_criteria_1">Leadership course</li></ul>
<h2>Employer contact details</h2><div id="contact_details">
<p id="contact_details_name">Jo Secret</p><p>jo.secret@nhs.net</p></div></body></html>"""
SRC = {"source_id": "nhsjobs"}
DEFAULTS = {"user_agent": "test", "min_seconds_between_requests": 0}
SETTINGS = {"allowed_hosts": ["beta.jobs.nhs.uk"], "max_minutes": 5, "max_pages": 100, "batch_size": 2}


PAGE, LONG = PAGE.replace("{more}", ""), PAGE.replace("{more}", "<li>Care for patients well.</li>" * 40)


def feed(i, sha="v1", closing="2027-01-10", host="beta.jobs.nhs.uk"):
    return {"schema": "raw_observation/1", "observation_id": f"o{i}{sha}", "source_id": "nhsjobs",
            "observed_date": "2026-12-22", "source_record_id": str(i), "content_sha256_original": sha,
            "record_url": f"https://{host}/candidate/jobadvert/R-{i}",
            "mapped": {"title": "Clinic Nurse", "employer": "Trust A", "location": "Leeds, LS1 4AP",
                       "description": "Join our clinic...", "pay_text": "£30.27",
                       "closing_date_text": closing}}


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.base = Path(self.tmp.name)
        self.patches = [mock.patch.object(common, n, self.base / d) for n, d in
                        [("OBSERVATIONS", "observations"), ("FULLTEXT", "fulltext"), ("DERIVED", "derived")]]
        self.patches += [mock.patch.object(common, "log_run"),
                         mock.patch.object(cc, "robots_allows", return_value=True)]
        for p in self.patches:
            p.start()

    def tearDown(self):
        for p in self.patches:
            p.stop()
        self.tmp.cleanup()

    def store(self, *records, run="r1"):
        common.write_jsonl(self.base / "observations/nhsjobs/2026-12-22" / f"{run}.jsonl", records)

    def read(self, fetch=None, run="f1", **settings):
        fetch = fetch or (lambda url, d: (200, PAGE.replace("{ref}", url.rsplit("/", 1)[1]).encode()))
        with mock.patch.object(cc, "fetch", side_effect=fetch) as f:
            result = ft.run("nhsjobs", SETTINGS | settings, DEFAULTS, run, "2026-12-22T06:00:00Z")
        return result, [c.args[0].rsplit("-", 1)[1] for c in f.call_args_list]

    def pages(self):
        return list(common.iter_advert_pages("nhsjobs"))


class TestParser(unittest.TestCase):
    def test_sections_facts_and_no_contacts(self):
        p = ft.parse_page(PAGE.replace("{ref}", "R-1"))
        s = p["sections"]
        self.assertEqual(s["main_duties"],
                         "You will use an AI scribe.\nNMC registration as a registered nurse is required.")
        self.assertEqual(s["job_responsibilities"], "Run clinics.\nTeach staff.")
        self.assertEqual(s["person_specification"],
                         "Qualifications (essential):\nNursing degree\n"
                         "Qualifications (desirable):\nLeadership course")
        self.assertEqual(p["facts"]["salary"], "£30.27 an hour")
        self.assertEqual(p["facts"]["working pattern"], "Full-time, Part-time")
        self.assertNotIn("Secret", str(p))
        self.assertNotIn("MOBILE", str(p))

    def test_recognises_the_right_advert(self):
        url = "https://beta.jobs.nhs.uk/candidate/jobadvert/C9349-26-1670"
        p = ft.parse_page(PAGE.replace("{ref}", "349-MRI-7852983"))      # the trust's own reference
        self.assertIsNone(ft.page_problem(p, {"url": url, "title": "Clinic nurse"}))
        self.assertIsNone(ft.page_problem(p, {"url": url, "title": "x", "reference": "349-MRI-7852983"}))
        self.assertEqual(ft.page_problem(p, {"url": url, "title": "Porter", "reference": "zz"}),
                         "not recognised as this advert")
        bare = ft.parse_page("<h1>Clinic Nurse</h1><p>See attachment</p>")
        self.assertEqual(ft.page_problem(bare, {"url": url, "title": "Clinic Nurse"}), "no duties found")

    def test_page_that_only_points_to_attachments_is_partial(self):
        page = {"sections": {"job_responsibilities": "Please see the attached job description."}}
        self.assertEqual(normalize.page_coverage(page), "partial")
        page["sections"]["main_duties"] = "Care for patients. " * 60
        self.assertEqual(normalize.page_coverage(page), "full")

    def test_unclosed_paragraph_does_not_swallow_the_page(self):
        p = ft.parse_page('<div><p id="job_description"><p>Duties here</div><h2>Employer contact details</h2>'
                          '<p id="contact_details_name">Jo Secret</p>')
        self.assertEqual(p["sections"]["main_duties"], "Duties here")
        self.assertNotIn("Secret", str(p))

    def test_line_breaks(self):
        self.assertEqual(ft.tidy(["Help the" + ft.SOFT + "Trust grow." + ft.SOFT + "Run clinics" + ft.SOFT + "- teach"]),
                         "Help the Trust grow.\nRun clinics\n- teach")


class TestReading(Base):
    def test_reads_once_soonest_closing_first_and_redacts(self):
        self.store(feed(1, closing="2027-02-01"), feed(2, closing="2026-12-23"), feed(3, host="other.org"))
        (status, _n, done, msg), order = self.read()
        self.assertEqual((status, done, order), ("OK", 2, ["2", "1"]))
        self.assertIn("1 on other sites skipped", msg)
        text = str(self.pages())
        self.assertIn("[REDACTED_PHONE]", text)
        self.assertNotIn("567890", text)
        self.assertEqual(self.read(run="f2")[1], [])       # nothing is read twice

    def test_changed_advert_is_read_again_after_new_ones(self):
        self.store(feed(1))
        self.read()
        self.store(feed(1, sha="v2", closing="2026-12-23"), feed(4), run="r2")
        self.assertEqual(self.read(run="f2")[1], ["4", "1"])

    def test_gone_page_not_retried_but_failure_is(self):
        self.store(feed(1), feed(2))

        def fetch(url, d):
            if url.endswith("R-1"):
                raise urllib.error.HTTPError(url, 404, "gone", {}, None)
            raise urllib.error.URLError("blip")
        self.read(fetch)
        self.assertEqual([p["page_status"] for p in self.pages()], ["GONE"])
        self.assertEqual(self.read(run="f2")[1], ["2"])

    def test_refusal_stops_at_once(self):
        self.store(*[feed(i) for i in range(5)])

        def refuse(url, d):
            raise urllib.error.HTTPError(url, 403, "no", {}, None)
        (status, _n, _d, msg), order = self.read(refuse)
        self.assertEqual((status, len(order)), ("PARTIAL", 1))
        self.assertIn("403", msg)

    def test_layout_change_stops_and_stores_no_text(self):
        self.store(*[feed(i) for i in range(40)])
        (status, _n, done, msg), _o = self.read(lambda u, d: (200, b"<h1>New site</h1><p>text</p>"))
        self.assertEqual((status, done), ("PARTIAL", 20))
        self.assertIn("layout", msg)
        self.assertTrue(all(p["sections"] == {} for p in self.pages()))

    def test_time_budget(self):
        self.store(*[feed(i) for i in range(3)])
        (status, _n, done, msg), _o = self.read(max_minutes=0)
        self.assertEqual((status, done), ("OK", 0))
        self.assertIn("3 still to read", msg)


class TestThroughPipeline(Base):
    def test_full_text_drives_analysis_and_about_us_does_not(self):
        self.store(feed(1), feed(2))
        self.read(lambda u, d: (200, LONG.replace("{ref}", "R-1").encode()), max_pages=1)
        normalize.main()
        recs = {r["source_record_id"]: r for r in common.read_jsonl(self.base / "derived/normalized/nhsjobs.jsonl")}
        r1 = recs["1"]
        self.assertEqual((r1["text_coverage"], recs["2"]["text_coverage"]), ("full", "overview"))
        self.assertEqual(r1["observed"]["pay"]["value"]["period"], "hour")
        self.assertEqual(r1["observed"]["afc_band"]["value"], ["7"])
        self.assertNotIn("machine learning", r1["observed"]["description"]["value"])
        rules = cr.run(dd.cluster(list(recs.values()), 0.85, 45, {}),
                       common.load_yaml(common.CONFIG / "taxonomy.yaml"),
                       common.load_yaml(common.CONFIG / "ai_lexicon.yaml"))
        full = dc.full_text_only(rules)
        self.assertEqual((len(rules), len(full)), (2, 1))
        self.assertEqual(full[0]["role_family"]["value"], "nursing_midwifery")
        self.assertTrue(full[0]["ai"]["headline_ai_role_content"])
        self.assertEqual({m["term_id"] for m in full[0]["ai"]["mentions"]}, {"ai_acronym", "ai_scribe"})
        self.assertEqual(full[0]["ai"]["about_us_mentions"][0]["term_id"], "machine_learning")
        self.assertTrue(bdd.mentions_keyword(r1, "AI scribe"))
        self.assertFalse(bdd.mentions_keyword(r1, "machine learning"))

    def test_parallel_classification_gives_identical_results(self):
        clusters = [helpers.make_cluster(f"c{i}", "Nurse", f"NMC registration needed. Use AI tools on ward {i}.")
                    for i in range(50)]
        tax = common.load_yaml(common.CONFIG / "taxonomy.yaml")
        lex = common.load_yaml(common.CONFIG / "ai_lexicon.yaml")
        single = cr.run(clusters, tax, lex)
        with mock.patch.object(cr, "PARALLEL_FROM", 1):
            self.assertEqual(cr.run(clusters, tax, lex), single)

    def test_same_text_in_different_places_stays_separate(self):
        text = "Caring for patients on the ward every day. " * 12
        a, b = (helpers.make_normalized(f"o{i}", "nhsjobs", "Nurse", "Trust A", text, "2026-12-22",
                                        record_id=str(i), closing="2027-01-10") for i in (1, 2))
        a["observed"]["location"], b["observed"]["location"] = helpers.field("Leeds"), helpers.field("York")
        self.assertEqual(len(dd.cluster([a, b], 0.85, 45, {})), 2)


if __name__ == "__main__":
    unittest.main()
