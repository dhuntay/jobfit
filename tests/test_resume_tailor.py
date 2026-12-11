"""Offline regression checks for Phase 3A. No APIs, LLMs or real applications."""
from __future__ import annotations

from contextlib import closing
from copy import deepcopy
import json
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest.mock import patch

from jobfit.resume_tailor import (TailoringError, build_draft, load_bank, read_job,
                                  write_draft)
from jobfit.resume_cli import run as cli_run

from fixture_resume import make_resume_fixture


def _temp_db(path: Path, *, description: str = "", status: str = "shortlist", title: str = "Sr. Site Reliability Engineer"):
    with closing(sqlite3.connect(path)) as db, db:
        db.execute("CREATE TABLE discoveries (id INTEGER PRIMARY KEY, company TEXT, title TEXT, location TEXT, url TEXT, status TEXT, score INTEGER, description TEXT)")
        db.execute("INSERT INTO discoveries VALUES (1,?,?,?,?,?,?,?)", (
            "Example", title, "Remote, US", "https://jobs.example.org/engineering/sre1", status, 100, description))


class ResumeTailorTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.bank_path, self.master, self.profile = make_resume_fixture(folder.name)
        self.bank, self.evidence = load_bank(self.bank_path, self.master, self.profile)

    def _job(self, description, title="Sr. Site Reliability Engineer"):
        return {"id": 1, "title": title, "company": "Example", "location": "Remote, US",
                "status": "shortlist", "score": 100, "url": "https://jobs.example.org/sre1",
                "description": description}

    def test_bank_loads_fictional_employment(self):
        self.assertEqual(len(self.bank["jobs"]), 1)
        self.assertEqual(self.bank["jobs"][0]["dates"], "2022 to 2026")

    def test_original_resume_verification_blocks_modified_document(self):
        with tempfile.TemporaryDirectory() as td:
            altered = Path(td) / "master.docx"
            altered.write_bytes(self.master.read_bytes() + b"changed")
            with self.assertRaisesRegex(TailoringError, "different"):
                load_bank(self.bank_path, altered, self.profile)

    def test_profile_evidence_rejects_unverified_professional_bullet(self):
        with tempfile.TemporaryDirectory() as td:
            bad = deepcopy(self.bank)
            bad["jobs"][0]["bullets"][0]["evidence_ids"] = ["A01"]
            path = Path(td) / "bank.json"
            path.write_text(json.dumps(bad))
            with self.assertRaisesRegex(TailoringError, "nonprofessional"):
                load_bank(path, self.master, self.profile)

    def test_missing_paragraph_reference_rejected(self):
        with tempfile.TemporaryDirectory() as td:
            bad = deepcopy(self.bank)
            bad["jobs"][0]["bullets"][0]["source_paragraphs"] = [99999]
            path = Path(td) / "bank.json"
            path.write_text(json.dumps(bad))
            with self.assertRaisesRegex(TailoringError, "paragraph reference"):
                load_bank(path, self.master, self.profile)

    def test_reorders_one_existing_summary_paragraph(self):
        job = self._job("SRE Kubernetes AWS CI/CD automation")
        draft = build_draft(job, self.bank, self.evidence, self.master)
        self.assertEqual(draft["moves"][0]["sources"], [3])
        self.assertEqual(draft["moves"][0]["anchor"], 2)
        self.assertEqual(draft["status"], "DRAFT_REVIEW_REQUIRED")

    def test_unsupported_mentions_do_not_trigger_reordering(self):
        job = self._job("Go/Golang", title="Engineer")
        draft = build_draft(job, self.bank, self.evidence, self.master)
        self.assertEqual(draft["moves"], [])
        self.assertIn("Go / Golang", draft["mentioned_unverified"])

    def test_eligibility_flag_stays_in_review_data(self):
        job = self._job("U.S. citizenship due to the customers assigned to this role. Kubernetes required")
        draft = build_draft(job, self.bank, self.evidence, self.master)
        self.assertIn("citizenship", [x["category"] for x in draft["eligibility_flags"]])

    def test_read_job_rejects_location_review(self):
        with tempfile.TemporaryDirectory() as td:
            db = Path(td) / "d.sqlite3"
            _temp_db(db, status="review_location")
            with self.assertRaisesRegex(TailoringError, "verified-location"):
                read_job(db, job_id=1)

    def test_read_job_by_url_and_connection_closes_on_windows(self):
        with tempfile.TemporaryDirectory() as td:
            db = Path(td) / "d.sqlite3"
            _temp_db(db)
            result = read_job(db, url="https://jobs.example.org/engineering/sre1?utm_source=abc")
            self.assertEqual(result["id"], 1)
            db.unlink()
            self.assertFalse(db.exists())

    def test_read_job_missing_db_does_not_create(self):
        with tempfile.TemporaryDirectory() as td:
            db = Path(td) / "no.sqlite3"
            with self.assertRaises(FileNotFoundError):
                read_job(db, job_id=1)
            self.assertFalse(db.exists())

    def test_docx_and_audit_produced_without_touching_master(self):
        with tempfile.TemporaryDirectory() as td:
            initial = self.master.read_bytes()
            draft = build_draft(self._job("SRE Kubernetes Prometheus Python"), self.bank, self.evidence, self.master)
            folder = write_draft(draft, Path(td), self.master, self.profile)
            self.assertTrue((folder / "resume.docx").is_file())
            self.assertTrue((folder / "resume.md").is_file())
            self.assertTrue((folder / "review.md").is_file())
            self.assertTrue((folder / "provenance.json").is_file())
            from docx import Document
            doc = Document(folder / "resume.docx")
            content = "\n".join(p.text for p in doc.paragraphs)
            self.assertIn("Professional Experience", content)
            self.assertIn("Fictional Infrastructure Co.", content)
            original = Document(self.master)
            self.assertEqual(len(doc.paragraphs), len(original.paragraphs))
            self.assertIn("Implemented an SLI/SLO-based reviews.", content)
            self.assertEqual(doc.sections[0]._sectPr.xml, original.sections[0]._sectPr.xml)
            self.assertEqual(doc.styles.element.xml, original.styles.element.xml)
            audit = json.loads((folder / "provenance.json").read_text(encoding="utf-8"))
            self.assertGreaterEqual(audit["wording_retention"], 0.90)
            self.assertEqual(audit["employment_count"], 1)
            for checks in audit["checks"].values():
                self.assertTrue(all(checks.values()), checks)
            self.assertEqual(self.master.read_bytes(), initial)

    def test_promotes_fictional_source_bullets_and_keeps_roles(self):
        job = self._job("SLIs/SLOs, error budgets, Prometheus, Grafana, Kubernetes, Jenkins, AWS")
        draft = build_draft(job, self.bank, self.evidence, self.master)
        from docx import Document

        with tempfile.TemporaryDirectory() as td:
            folder = write_draft(draft, Path(td), self.master, self.profile)
            paragraphs = [p.text for p in Document(folder / "resume.docx").paragraphs]
            self.assertTrue(paragraphs[2].startswith("Tracked service SLOs"))
            self.assertTrue(paragraphs[6].startswith("Containerization"))
            self.assertTrue(paragraphs[10].startswith("Implemented an SLI/SLO"))
            self.assertTrue(paragraphs[11].startswith("Configured and managed Prometheus"))
            self.assertTrue(paragraphs[12].startswith("Participated"))
            report = (folder / "review.md").read_text(encoding="utf-8")
            self.assertIn("Professional Experience", report)
            self.assertIn("CKA validity", report)
            audit = json.loads((folder / "provenance.json").read_text(encoding="utf-8"))
            self.assertGreaterEqual(audit["wording_retention"], 0.90)

    def test_category_plans_reuse_master_and_keep_home_lab_separate(self):
        cases = (
            ("OpenShift Platform Engineer", "openshift-platform", "OpenShift Kubernetes GitOps Helm", (13,)),
            ("AI Infrastructure Engineer", "ai-infrastructure", "Python Terraform Kubernetes GitOps Helm", (13,)),
            ("Site Reliability Engineer", "sre", "SLOs Prometheus Kubernetes", (11, 12)),
        )
        from docx import Document

        master = Document(self.master)
        for title, category, description, promoted in cases:
            with self.subTest(category=category), tempfile.TemporaryDirectory() as td:
                draft = build_draft(self._job(description, title), self.bank, self.evidence, self.master)
                self.assertEqual(draft["category"], category)
                self.assertEqual(draft["moves"][-1]["sources"], list(promoted))
                folder = write_draft(draft, Path(td), self.master, self.profile)
                doc = Document(folder / "resume.docx")
                self.assertEqual(len(doc.paragraphs), len(master.paragraphs))
                self.assertEqual(doc.styles.element.xml, master.styles.element.xml)
                body = [p.text for p in doc.paragraphs]
                self.assertEqual(body.count("Fictional Infrastructure Co., 2022 to 2026"), 1)
                self.assertTrue(body.index("Fictional Infrastructure Co., 2022 to 2026") < body.index("Education"))

    def test_category_can_be_overridden_for_an_ambiguous_title(self):
        job = self._job("OpenShift Kubernetes GitOps", title="Engineer")
        draft = build_draft(job, self.bank, self.evidence, self.master, category="openshift-platform")
        self.assertEqual(draft["category"], "openshift-platform")
        self.assertEqual(draft["moves"][0]["sources"], [4])

    def test_below_minimum_is_rejected_before_publish(self):
        from docx import Document

        def write_incomplete(draft, target, master):
            Document().save(target)

        draft = build_draft(self._job("SRE"), self.bank, self.evidence, self.master)
        with tempfile.TemporaryDirectory() as td:
            with patch("jobfit.resume_tailor.render_docx", side_effect=write_incomplete):
                with self.assertRaisesRegex(TailoringError, "below the 90% minimum"):
                    write_draft(draft, Path(td), self.master, self.profile)
            self.assertEqual(list(Path(td).iterdir()), [])

    def test_dry_run_no_output_and_no_application(self):
        with tempfile.TemporaryDirectory() as td:
            db = Path(td) / "d.sqlite3"
            _temp_db(db, description="Kubernetes Prometheus SRE")
            out = Path(td) / "drafts"
            value = cli_run(["--job-id", "1", "--db", str(db), "--bank", str(self.bank_path),
                             "--master", str(self.master), "--profile", str(self.profile),
                             "--out", str(out), "--dry-run"])
            self.assertEqual(value, 0)
            self.assertFalse(out.exists())


if __name__ == "__main__":
    unittest.main()
