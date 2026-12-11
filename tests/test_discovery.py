import json
import sqlite3
from pathlib import Path
import tempfile
import unittest

from jobfit.discovery import (
    Job, assess, DiscoveryStore, fetch_source,
    load_sources, parse_ashby, parse_greenhouse, parse_lever,
)
from jobfit.discovery_cli import run


def job(title, location, desc="Kubernetes, Terraform, OpenShift", workplace=""):
    return Job("greenhouse", "test", "Example", title, title, location, workplace, "https://example.com/"+title, desc)


class DiscoveryTests(unittest.TestCase):
    def test_open_shift_us_remote_shortlisted(self):
        d = assess(job("OpenShift Platform Engineer", "Remote - United States"))
        self.assertEqual(d.status, "shortlist")
        self.assertGreaterEqual(d.score, 95)

    def test_openshift_systems_administrator_matches_with_location_screening(self):
        title = "OpenShift Systems Administrator"
        cases = (
            ("United States - Remote", "Remote", "shortlist"),
            ("Remote", "Remote", "review_location"),
            ("Remote - Canada", "Remote", "skip"),
        )
        for location, workplace, expected in cases:
            with self.subTest(location=location):
                decision = assess(job(title, location, "OpenShift Virtualization and VMware", workplace))
                self.assertEqual(decision.status, expected)
                if expected == "shortlist":
                    self.assertEqual(decision.score, 100)

    def test_ansible_title_variants_are_targeted_roles(self):
        for title in ("Ansible Automation Engineer", "Senior Engineer - Ansible",
                      "Red Hat Ansible Automation Platform Administrator", "Ansible Consultant"):
            with self.subTest(title=title):
                decision = assess(job(title, "Remote - United States", "Configuration management"))
                self.assertEqual(decision.status, "shortlist")
                self.assertIn("Ansible automation role", decision.reason)

    def test_general_automation_title_needs_ansible_infrastructure_work(self):
        self.assertEqual(assess(job("Infrastructure Automation Engineer", "Charlotte, NC",
                                    "Build and maintain Ansible playbooks.", "On-site")).status, "shortlist")
        self.assertEqual(assess(job("Automation Engineer", "Remote",
                                    "Manage provisioning through Ansible.", "Remote")).status, "review_location")
        self.assertEqual(assess(job("Automation Engineer", "Remote - United States",
                                    "Selenium; familiarity with Ansible is a plus.")).status, "skip")
        self.assertEqual(assess(job("QA Automation Engineer", "Remote - United States",
                                    "Write test cases and review Ansible playbooks.")).status, "skip")

    def test_remote_comma_us_is_shortlisted(self):
        self.assertEqual(assess(job("Sr. Site Reliability Engineer", "Remote, US")).status, "shortlist")

    def test_remote_hyphen_no_space_us_is_shortlisted(self):
        self.assertEqual(assess(job("Platform Engineer", "Remote- US")).status, "shortlist")

    def test_remote_parenthesized_us_is_shortlisted(self):
        self.assertEqual(assess(job("Platform Engineer", "Remote (US)")).status, "shortlist")

    def test_junior_sre_canada_mississauga_skipped(self):
        d = assess(job("Canada- Jr Software Engineer (SRE)", "Remote or Mississauga", workplace="Hybrid"))
        self.assertEqual(d.status, "skip")
        self.assertIn("Entry-level", d.reason)

    def test_senior_role_with_junior_mention_in_description_kept(self):
        d = assess(job("Senior Site Reliability Engineer", "Remote - United States", "Mentor junior engineers; Kubernetes"))
        self.assertEqual(d.status, "shortlist")

    def test_canada_title_with_generic_remote_is_skipped(self):
        d = assess(job("Canada - Site Reliability Engineer", "Remote", workplace="Remote"))
        self.assertEqual(d.status, "skip")

    def test_sre_charlotte_hybrid_shortlisted(self):
        self.assertEqual(assess(job("Senior Site Reliability Engineer", "Charlotte, NC", workplace="Hybrid")).status, "shortlist")

    def test_non_us_on_site_excluded(self):
        self.assertEqual(assess(job("OpenShift Platform Engineer", "London, UK", workplace="On-site")).status, "skip")

    def test_remote_unknown_location_requires_review(self):
        self.assertEqual(assess(job("AI Infrastructure Engineer", "Remote", workplace="Remote")).status, "review_location")

    def test_remote_canada_not_us(self):
        self.assertEqual(assess(job("OpenShift Engineer", "Remote - Canada", workplace="Remote")).status, "skip")

    def test_explicit_onsite_not_overridden_by_remote_word_in_description(self):
        d = assess(job("OpenShift Platform Engineer", "Boston, MA, United States", "Not remote. Kubernetes and GitOps", workplace="On-site"))
        self.assertEqual(d.status, "skip")

    def test_unrelated_role_excluded(self):
        self.assertEqual(assess(job("Sales Engineer", "Remote - United States")).status, "skip")

    def test_generic_platform_needs_relevant_tech(self):
        d = assess(job("Platform Engineer", "Remote - USA", "Design user experience and marketing workflows"))
        self.assertEqual(d.status, "skip")

    def test_greenhouse_parse_realistic(self):
        payload = {"jobs": [{"id": 123, "title": "Senior OpenShift Platform Engineer", "absolute_url": "https://boards.greenhouse.io/x/123", "location": {"name": "Remote - US"}, "content": "<p>Kubernetes &amp; GitOps</p>"}]}
        result = parse_greenhouse(payload, "x", "X")
        self.assertEqual(result[0].source_job_id, "123")
        self.assertIn("Kubernetes & GitOps", result[0].description)

    def test_lever_parse_realistic(self):
        payload = [{"id": "a1", "text": "SRE", "hostedUrl": "https://jobs.lever.co/x/a1", "categories": {"location": "Remote - US"}, "workplaceType": "remote", "descriptionPlain": "Terraform"}]
        self.assertEqual(parse_lever(payload, "x", "X")[0].workplace, "remote")

    def test_ashby_parse_realistic(self):
        payload = {"jobs": [{"id": "a", "title": "AI Infrastructure Engineer", "jobUrl": "https://jobs.ashbyhq.com/x/a", "location": "Remote - USA", "isRemote": True, "descriptionHtml": "<p>OpenShift</p>"}]}
        self.assertEqual(parse_ashby(payload, "x", "X")[0].workplace, "Remote")

    def test_query_prevents_arbitrary_hostnames(self):
        with self.assertRaises(ValueError):
            fetch_source({"provider": "greenhouse", "board": "../evil", "company": "E"}, requester=lambda u: {})

    def test_lever_paging_stops(self):
        seen = []
        def request(url):
            seen.append(url)
            return [{"id": "abc", "text": "SRE", "hostedUrl": "https://jobs.lever.co/test/abc"}]
        result = fetch_source({"provider": "lever", "board": "test", "company": "Test"}, requester=request)
        self.assertEqual(len(result), 1)
        self.assertEqual(len(seen), 1)

    def test_sqlite_stable_id_and_refresh(self):
        with tempfile.TemporaryDirectory() as temp:
            store = DiscoveryStore(Path(temp) / "disc.db")
            item = job("OpenShift Platform Engineer", "Remote - USA")
            first = assess(item)
            store.save(item, first)
            store.save(item, first)
            self.assertEqual(store.count(), 1)
            self.assertEqual(len(store.list()), 1)

    def test_connection_closed_after_context(self):
        # Important on Windows: a live sqlite3 handle prevents temp cleanup.
        with tempfile.TemporaryDirectory() as temp:
            store = DiscoveryStore(Path(temp) / "closed.db")
            with store._connect() as connection:
                self.assertEqual(connection.execute("SELECT 1").fetchone()[0], 1)
            with self.assertRaises(sqlite3.ProgrammingError):
                connection.execute("SELECT 1")

    def test_connection_closed_after_exception(self):
        with tempfile.TemporaryDirectory() as temp:
            store = DiscoveryStore(Path(temp) / "closed_error.db")
            with self.assertRaisesRegex(RuntimeError, "simulated failure"):
                with store._connect() as connection:
                    connection.execute("SELECT 1")
                    raise RuntimeError("simulated failure")
            with self.assertRaises(sqlite3.ProgrammingError):
                connection.execute("SELECT 1")

    def test_demo_cli_no_network(self):
        with tempfile.TemporaryDirectory() as temp:
            fixture = Path(temp) / "jobs.json"
            fixture.write_text(json.dumps([job("OpenShift Platform Engineer", "Remote - USA").__dict__]), encoding="utf8")
            db = Path(temp) / "db.sqlite3"
            self.assertEqual(run(["--db", str(db), "demo", "--fixture", str(fixture)]), 0)
            self.assertTrue(db.exists())

    def test_config_validation(self):
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / "sources.json"
            path.write_text('{"sources":[{"provider":"ashby","board":"sample","company":"Example"}]}')
            self.assertEqual(len(load_sources(path)), 1)
            path.write_text('{"sources":[{"provider":"ashby","board":"../../bad","company":"Example"}]}')
            with self.assertRaises(ValueError):
                load_sources(path)


if __name__ == "__main__":
    unittest.main()
