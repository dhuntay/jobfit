import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from jobfit.application_agent import ApplicationLedger, read_shortlist, prepare_answers
from jobfit.discovery import Decision, DiscoveryStore, Job, assess
from jobfit.eligibility import load_saved_shortlist
from jobfit.employer_exclusions import employer_excluded
from jobfit.notifications import collect_archived_new_jobs
from jobfit.qualification import rank_saved_jobs

PROFILE = Path(__file__).resolve().parents[1] / "tests/fixtures/candidate.json"


class EmployerExclusionsTests(unittest.TestCase):
    def test_variants_and_unrelated_names(self):
        for name in ("TEKSystems", "TEK Systems, Inc.", "ntt-data", "NTT DATA Corporation", "Infosys Ltd."):
            self.assertTrue(employer_excluded(name), name)
        for name in ("NTT DataWorks", "Infosys Research Partners", "Other TEKsystems"):
            self.assertFalse(employer_excluded(name), name)

    def test_previously_shortlisted_rows_are_not_recommended_or_queued(self):
        with TemporaryDirectory() as folder:
            path = Path(folder) / "discoveries.sqlite3"
            store = DiscoveryStore(path)
            for i, employer in enumerate(("Infosys Limited", "TEK Systems", "NTT DATA, Inc.", "Other")):
                job = Job(provider="greenhouse", board="example", source_job_id=str(i+1),
                          company=employer, title="Senior Site Reliability Engineer", location="Remote, US",
                          workplace="remote", url=f"https://job-boards.greenhouse.io/example/jobs/{i+1}",
                          description="Kubernetes and Prometheus", published="2026-11-22")
                self.assertEqual(assess(job).status, "skip" if i < 3 else "shortlist")
                store.save(job, Decision("shortlist", 100-i, "Legacy shortlist"))
            self.assertEqual([row["company"] for row in store.list(limit=1)], ["Other"])
            self.assertEqual([row["company"] for row in load_saved_shortlist(path, 1)], ["Other"])
            self.assertEqual([row["company"] for row in rank_saved_jobs(path, PROFILE)], ["Other"])
            self.assertEqual([job["company"] for job, _, _ in read_shortlist(path, PROFILE)], ["Other"])

    def test_archived_notification_ignores_old_excluded_shortlist(self):
        with TemporaryDirectory() as folder:
            path = Path(folder)
            (path / "jobfit-1.json").write_text(json.dumps({"schema": 1, "new_jobs": [
                {"status": "shortlist", "company": "Infosys, Ltd.", "url": "https://example.org/a"},
                {"status": "shortlist", "company": "Unrelated", "url": "https://example.org/b"},
            ]}), encoding="utf-8")
            self.assertEqual([row["company"] for row in collect_archived_new_jobs(path)], ["Unrelated"])

    def test_legacy_application_is_hidden_but_retained_and_cannot_advance(self):
        with TemporaryDirectory() as folder:
            ledger = ApplicationLedger(Path(folder) / "queue.sqlite3")
            with ledger.transaction() as db:
                db.execute("""INSERT INTO application_records
                    (posting_key,discovery_id,employer,title,location,url,state,snapshot,updated_at)
                    VALUES ('legacy',1,'NTT DATA','SRE','US','https://example.org','needs_review','{}','2026-11-22')""")
            self.assertEqual(ledger.dashboard_rows(), [])
            self.assertEqual(ledger.view(), [])
            self.assertEqual(ledger.view(1)["employer"], "NTT DATA")
            with self.assertRaisesRegex(ValueError, "excluded"):
                ledger.approve(1)
            with self.assertRaisesRegex(ValueError, "excluded"):
                ledger.simulate(1, "rev")
            with self.assertRaisesRegex(ValueError, "excluded"):
                ledger.prepare(1, {"company": "NTT DATA"}, {}, {}, None, {})


class ConfirmedAnswersTests(unittest.TestCase):
    def test_public_binary_answer_reuses_exact_scope_and_visible_choice_values(self):
        question = "Have you ever been employed by Roper Technologies or any of its subsidiaries or affiliated companies?"
        field = {"id": "q", "kind": "choice", "label": question, "required": True,
                 "choices": ["a", "b"], "choice_labels": {"a": "Yes", "b": "No"}}
        form = {"posting_key": "x", "origin": "public", "workflow": "example", "fields": [field]}
        answers, missing, _ = prepare_answers(form, {"roper_affiliation": "No"}, None)
        self.assertEqual(answers, {"q": "b"})
        self.assertFalse(missing)
        field["label"] = question.replace("Roper Technologies", "Other Corporation")
        self.assertIn("q", prepare_answers(form, {"roper_affiliation": "No"}, None)[1])
        field["label"] = question
        field["choice_labels"] = {"a": "No", "b": "No"}
        self.assertIn("q", prepare_answers(form, {"roper_affiliation": "No"}, None)[1])

    def test_shared_verified_settings_reused_without_copying_protected_profile(self):
        with TemporaryDirectory() as folder:
            path = Path(folder)
            def test_crypt(value, **_):
                return value[::-1]
            shared = ApplicationLedger(path / "main.sqlite3", crypt=test_crypt)
            shared.configure("verified", {"roper_affiliation": "No", "first_name": "Synthetic"})
            secondary = ApplicationLedger(path / "pilot.sqlite3", crypt=test_crypt, shared_profile_db=shared.path)
            self.assertEqual(secondary.setting("verified")["roper_affiliation"], "No")
            with secondary.transaction() as db:
                self.assertIsNone(db.execute("SELECT 1 FROM application_settings WHERE name='verified'").fetchone())
