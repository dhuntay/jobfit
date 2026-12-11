"""Offline Phase 2C regression tests; never contact job boards or models."""
import contextlib
import io
import json
from pathlib import Path
import sqlite3
import tempfile
import unittest

from jobfit.discovery import Decision, DiscoveryStore, Job
from jobfit.qualification import (
    _hits, index_profile_evidence, load_profile, rank_job, rank_saved_jobs,
)
from jobfit.qualification_cli import run as run_cli


PROFILE = {
    "evidence": [
        {"id": "P01", "category": "professional", "claim": "Production OpenShift Kubernetes Terraform Prometheus and Python"},
        {"id": "P02", "category": "professional", "claim": "SRE with SLIs/SLOs and error budgets"},
        {"id": "L01", "category": "home_lab", "claim": "Ollama, Qdrant and MCP in personal AI lab"},
        {"id": "A01", "category": "ai_projects", "claim": "RAG prototype using Qdrant"},
        {"id": "C01", "category": "credentials", "claim": "CKA listed; expiration unknown"},
    ]
}


def posting(title="Senior Site Reliability Engineer", description="Kubernetes Terraform and Prometheus", source_id="j1"):
    return Job("greenhouse", "sample", "ExampleCo", source_id, title,
               "Remote, US", "remote", "https://example.com/" + source_id, description)


class QualificationTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.db = self.root / "jobs.db"
        self.profile = self.root / "profile.json"
        self.profile.write_text(json.dumps(PROFILE), encoding="utf-8")

    def save(self, *jobs):
        store = DiscoveryStore(self.db)
        for job in jobs:
            store.save(job, Decision("shortlist", 76, "test"))

    def rank(self, job):
        return rank_job(job, index_profile_evidence(load_profile(self.profile)))

    def test_professional_skills_have_traceable_evidence(self):
        job = {"id": 1, "title": "Senior SRE", "company": "Example", "location": "Remote US",
               "url": "https://example.com", "status": "shortlist", "score": 95,
               "description": "Kubernetes Terraform Prometheus and Python"}
        result = self.rank(job)
        names = {x["name"]: x["evidence_ids"] for x in result["professional_evidence"]}
        self.assertIn("Kubernetes", names)
        self.assertIn("P01", names["Kubernetes"])
        self.assertIn("Prometheus / Alertmanager", names)
        self.assertEqual([], result["personal_project_evidence"])

    def test_personal_projects_not_mislabeled_professional(self):
        job = {"id": 1, "title": "AI Platform Engineer", "company": "Example", "location": "Remote US",
               "url": "https://example.com", "status": "shortlist", "score": 85,
               "description": "Requires MCP, Ollama and Qdrant tooling"}
        result = self.rank(job)
        project_names = {x["name"] for x in result["personal_project_evidence"]}
        self.assertEqual(set(), {x["name"] for x in result["professional_evidence"]})
        self.assertTrue({"Ollama", "Qdrant", "Model Context Protocol"}.issubset(project_names))

    def test_nvidia_gpu_operator_not_fabricated(self):
        job = {"id": 1, "title": "AI Infrastructure Engineer", "company": "Example",
               "location": "Remote US", "url": "https://example.com", "status": "shortlist",
               "score": 80, "description": "Experience with NVIDIA GPU Operator and Kubernetes"}
        result = self.rank(job)
        self.assertIn("NVIDIA GPU Operator", result["mentioned_but_not_documented"])
        self.assertNotIn("NVIDIA GPU Operator", {x["name"] for x in result["professional_evidence"]})

    def test_cka_listed_but_never_assumed_current(self):
        job = {"id": 1, "title": "OpenShift Engineer", "company": "Example",
               "location": "Remote US", "url": "https://example.com", "status": "shortlist",
               "score": 90, "description": "Active CKA certification required"}
        result = self.rank(job)
        self.assertEqual("listed; validity unverified", result["listed_credentials_unverified"][0]["status"])
        self.assertNotIn("CKA credential", {x["name"] for x in result["professional_evidence"]})
        self.assertIn("certification", {x["category"] for x in result["explicit_eligibility_flags"]})

    def test_citizenship_flag_remains_in_separate_review(self):
        job = {"id": 1, "title": "Principal SRE", "company": "Zscaler",
               "location": "Remote USA", "url": "https://example.com", "status": "shortlist",
               "score": 98, "description": "U.S. citizenship due to the nature of the customers assigned to this role"}
        result = self.rank(job)
        self.assertIn("citizenship", {x["category"] for x in result["explicit_eligibility_flags"]})
        self.assertTrue(result["seniority_review"])

    def test_no_short_word_substring_false_positives(self):
        terms = _hits("ongoing monitoring and maintenance of the platform")
        self.assertNotIn("go", terms)
        self.assertNotIn("rag", terms)
        self.assertNotIn("mcp", terms)

    def test_html_job_skill_detected(self):
        job = {"id": 1, "title": "SRE", "company": "Example", "location": "Remote US",
               "url": "https://example.com", "status": "shortlist", "score": 70,
               "description": "<p>Experience with <strong>OpenShift</strong> and Terraform</p>"}
        self.assertIn("OpenShift", {x["name"] for x in self.rank(job)["professional_evidence"]})

    def test_rank_from_real_discovery_schema_read_only(self):
        self.save(posting(description="Kubernetes Terraform Prometheus Python"),
                  posting("Platform Engineer", "UnknownOnlySkill", "j2"))
        before = self.db.read_bytes()
        ranked = rank_saved_jobs(self.db, self.profile, 10)
        self.assertEqual(before, self.db.read_bytes())
        self.assertEqual(2, len(ranked))
        self.assertEqual("Senior Site Reliability Engineer", ranked[0]["title"])
        self.db.unlink()  # also verifies the read connection is closed on Windows

    def test_skipped_postings_are_not_ranked(self):
        store = DiscoveryStore(self.db)
        store.save(posting(source_id="skip"), Decision("skip", 0, "excluded"))
        self.assertEqual([], rank_saved_jobs(self.db, self.profile))

    def test_missing_database_read_does_not_create(self):
        with self.assertRaises(FileNotFoundError):
            rank_saved_jobs(self.db, self.profile)
        self.assertFalse(self.db.exists())

    def test_missing_or_duplicate_evidence_rejected(self):
        self.profile.write_text('{"evidence": []}', encoding="utf-8")
        with self.assertRaises(ValueError):
            load_profile(self.profile)
        self.profile.write_text(json.dumps({"evidence": [PROFILE["evidence"][0], PROFILE["evidence"][0]]}), encoding="utf-8")
        with self.assertRaises(ValueError):
            load_profile(self.profile)

    def test_invalid_limits(self):
        self.save(posting())
        for n in (0, -1, 1001):
            with self.assertRaises(ValueError):
                rank_saved_jobs(self.db, self.profile, n)

    def test_cli_json_is_parseable_for_future_runner(self):
        self.save(posting(description="Kubernetes Terraform Python"))
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            code = run_cli(["--db", str(self.db), "--profile", str(self.profile), "--format", "json"])
        self.assertEqual(0, code)
        report = json.loads(out.getvalue())
        self.assertEqual(1, len(report["jobs"]))
        self.assertIn("not qualification", report["message"])

    def test_cli_text_does_not_claim_automatic_applications(self):
        self.save(posting())
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            code = run_cli(["--db", str(self.db), "--profile", str(self.profile)])
        self.assertEqual(0, code)
        self.assertIn("No database changes or applications submitted", out.getvalue())

    def test_company_order_stable_when_score_ties(self):
        store = DiscoveryStore(self.db)
        a = posting(source_id="a")
        b = Job("greenhouse", "sample", "AAA", "b", a.title, a.location, a.workplace,
                "https://example.com/b", a.description)
        store.save(a, Decision("shortlist", 80, "test"))
        store.save(b, Decision("shortlist", 80, "test"))
        self.assertEqual("AAA", rank_saved_jobs(self.db, self.profile)[0]["company"])


if __name__ == "__main__":
    unittest.main()
