"""Offline validation of optional Phase 2C-B ATS source registry.
No HTTP calls, resumes, or application submissions.
"""
import json
from pathlib import Path
import unittest

from jobfit.discovery import assess, load_sources, fetch_source


SOURCES = Path(__file__).with_name("fixtures") / "sources-expanded.json"


class ExpandedSourcesTests(unittest.TestCase):
    def test_registry_loads_using_existing_discovery_contract(self):
        sources = load_sources(SOURCES)
        self.assertEqual({s["provider"] for s in sources},
                         {"greenhouse", "lever", "ashby", "weworkremotely", "remoteok"})
        self.assertEqual(len({(x["provider"], x["board"].lower()) for x in sources}), len(sources))

    def test_original_five_sources_remain(self):
        baseline = load_sources(SOURCES.with_name("sources.json"))
        expanded = load_sources(SOURCES)
        keys = {(s["provider"], s["board"], s["company"]) for s in expanded}
        self.assertTrue(all((s["provider"], s["board"], s["company"]) in keys for s in baseline))

    def test_providers_create_documented_public_get_endpoints(self):
        sources = load_sources(SOURCES)
        called = []

        def fake_get(url):
            called.append(url)
            if "ashbyhq.com" in url:
                return {"jobs": []}
            if "greenhouse.io" in url:
                return {"jobs": []}
            if "api.lever.co" in url:
                return []
            if "weworkremotely.com" in url:
                return b"<rss><channel/></rss>"
            if "remoteok.com" in url:
                return []
            self.fail("Unexpected outbound hostname: " + url)

        for source in sources:
            fetch_source(source, requester=fake_get)
        self.assertEqual(len(called), len(sources))
        self.assertEqual(len(set(called)), len(sources))
        self.assertTrue(all(url.startswith("https://") for url in called))

    def test_aggregate_feeds_keep_employer_identity_and_require_review(self):
        source = {"provider": "weworkremotely", "board": "remote-devops-sysadmin-jobs",
                  "company": "We Work Remotely"}
        rss = b"""<rss><channel><item>
          <title>Example Co: Site Reliability Engineer</title><region>United States</region>
          <link>https://weworkremotely.com/remote-jobs/example-role?tracking=1</link>
          <pubDate>Mon, 23 Nov 2026 06:02:30 +0000</pubDate>
          <description><![CDATA[<p>Kubernetes &amp; Terraform</p>]]></description>
        </item></channel></rss>"""
        job, = fetch_source(source, requester=lambda url: rss)
        self.assertEqual(job.company, "Example Co")
        self.assertEqual(job.published, "2026-11-23T06:02:30+00:00")
        self.assertEqual(job.url, "https://weworkremotely.com/remote-jobs/example-role")
        self.assertEqual(job.description, "Kubernetes & Terraform")
        self.assertEqual(assess(job).status, "review_location")

        remote = {"provider": "remoteok", "board": "devops", "company": "Remote OK"}
        posting = {"company": "TEKsystems", "position": "Platform Engineer", "id": "42",
                   "url": "https://remoteok.com/remote-jobs/example-42",
                   "description": "Kubernetes", "location": "United States"}
        jobs = fetch_source(remote, requester=lambda url: [
            {"legal": "attribute Remote OK"}, posting, {**posting, "url": "https://invalid.example/job"}
        ])
        self.assertEqual(len(jobs), 1)
        self.assertNotEqual(assess(jobs[0]).status, "skip")  # no built-in employer exclusions

    def test_registry_does_not_contain_passwords_or_submission_urls(self):
        raw = json.loads(SOURCES.read_text(encoding="utf-8"))
        for row in raw["sources"]:
            self.assertEqual(set(row), {"provider", "board", "company"})
            self.assertNotIn("/", row["board"])


if __name__ == "__main__":
    unittest.main()
