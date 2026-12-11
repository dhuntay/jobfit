from datetime import date
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from jobfit.application_agent import ApplicationLedger, attachment
from jobfit.application_experience import experience_summary


class ExperienceTests(unittest.TestCase):
    def test_part_time_start_is_elapsed_tenure_not_full_time_equivalence(self):
        profile = {"experience_timeline": {
            "it_start_year": 2009,
            "overall_it_experience_claim": "15+ years of professional IT experience",
            "blue_cross_blue_shield": {"start_month": "2012-10", "end_month": "2016-09"},
        }}
        result = experience_summary(profile, as_of=date(2026, 11, 22))
        self.assertEqual(result["minimum_calendar_years_since_it_start"], 16)
        self.assertEqual(result["blue_cross_calendar_months_inclusive"], 48)
        self.assertFalse(result["is_full_time_equivalent"])

    def test_retired_resume_cannot_reuse_catalog_approval(self):
        with TemporaryDirectory() as folder:
            path = Path(folder)
            ledger = ApplicationLedger(path / "queue.sqlite3", crypt=lambda value, **_: value)
            resume_path = path / "fixture.pdf"
            resume_path.write_bytes(b"%PDF-1.5 synthetic")
            resume = attachment(resume_path)
            ledger.configure("verified", {"approved_resume_hashes": [resume["sha256"]],
                                           "retired_resume_hashes": [resume["sha256"]]})
            job = {"id": 1, "company": "Example", "title": "SRE", "location": "US", "revision_sha256": "rev",
                   "url": "https://job-boards.greenhouse.io/example/jobs/1"}
            key = "greenhouse:example:1"
            qualification = {"professional_evidence": [{"name": "SRE"}], "discovery_score": 90,
                              "evidence_priority_points": 75, "explicit_eligibility_flags": [],
                              "seniority_review": False, "mentioned_but_not_documented": []}
            ident = ledger.adopt(job, key, qualification)
            form = {"posting_key": key, "origin": "fixture", "workflow": "fixture",
                    "fields": [{"id": "resume", "label": "Resume", "kind": "file", "key": "resume", "required": True}]}
            ledger.prepare(ident, job, qualification, form, resume, {})
            result = ledger.view(ident, private=True)
            self.assertFalse(result["prepared"]["resume_preapproved"])
            self.assertIn("superseded", result["reasons"])
            with self.assertRaises(ValueError):
                ledger.approve(ident)
