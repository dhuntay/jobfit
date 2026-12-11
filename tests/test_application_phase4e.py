from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from jobfit.application_agent import ApplicationLedger, encode
from jobfit.application_external import ExternalRegistry
from jobfit.application_interventions import classify, import_rows, reconstruction


KEY = "greenhouse:centralreach:4407401009"
URL = "https://job-boards.greenhouse.io/centralreach/jobs/4407401009"
JOB = {"id": 32, "company": "CentralReach", "title": "Senior SRE", "location": "Remote US",
       "url": URL, "revision_sha256": "saved"}
QUALIFICATION = {"professional_evidence": [{}]}


class ExternalSubmissionTests(unittest.TestCase):
    def test_unverified_artifact_holds_cross_ledger_without_claiming_success(self):
        with TemporaryDirectory() as folder:
            root = Path(folder)
            registry = ExternalRegistry(root / "external.sqlite3")
            ledger = ApplicationLedger(root / "queue.sqlite3", external_registry=registry.path)
            ident = ledger.adopt(JOB, KEY, QUALIFICATION)
            artifact = root / "evidence.txt"
            artifact.write_text(URL + "/confirmation", encoding="utf-8")
            registry.hold(JOB, artifact=artifact)
            self.assertEqual(registry.lookup(KEY)["status"], "RECONCILIATION_REQUIRED")
            self.assertIsNone(ledger.view(ident)["receipt"])
            with self.assertRaisesRegex(ValueError, "external submission"):
                ledger.simulate(ident, "saved")
            reopened = ApplicationLedger(root / "other.sqlite3", external_registry=registry.path)
            with self.assertRaisesRegex(ValueError, "external submission"):
                reopened.adopt(JOB, KEY, QUALIFICATION)

    def test_import_requires_observed_confirmation_and_is_idempotent(self):
        with TemporaryDirectory() as folder:
            root = Path(folder)
            registry = ExternalRegistry(root / "external.sqlite3")
            ledger = ApplicationLedger(root / "queue.sqlite3", external_registry=registry.path)
            ident = ledger.adopt(JOB, KEY, QUALIFICATION)
            receipt = {"mode": "live", "workflow": "official Greenhouse hosted form",
                       "confirmation": "Thank you for your application.", "confirmation_url": URL + "/confirmation",
                       "resume_sha256": "example"}
            ts = "2026-11-22T17:18:02+00:00"
            with ledger.transaction() as db:
                db.execute("UPDATE application_records SET state='submitted',receipt=?,submitted_at=? WHERE id=?",
                           (encode(receipt), ts, ident))
            with self.assertRaisesRegex(ValueError, "No trusted"):
                ledger.import_observed_submission(ident)
            with ledger.transaction() as db:
                db.execute("INSERT INTO application_events(application_id,state,at,note) VALUES(?,?,?,?)",
                           (ident, "submitted", ts, "User-authorized hosted submission confirmed by Greenhouse"))
            evidence = ledger.import_observed_submission(ident)
            self.assertEqual(evidence["submitted_at"], ts)
            self.assertEqual(ledger.import_observed_submission(ident), evidence)
            self.assertEqual(registry.lookup(KEY)["status"], "EXTERNALLY_SUBMITTED")
            self.assertEqual(registry.source_ledgers(), [ledger.path.resolve()])
            self.assertEqual(sum("Imported verified" in event["note"] for event in ledger.view(ident)["events"]), 1)
            registry.hold(JOB)
            self.assertEqual(registry.lookup(KEY)["status"], "EXTERNALLY_SUBMITTED")


class TranscriptTests(unittest.TestCase):
    def setUp(self):
        self.form = {"posting_key": KEY, "workflow": "pilot", "origin": "public", "fields": [
            {"id": "email", "label": "Email", "key": "email", "kind": "text", "required": True},
            {"id": "specific", "label": "Can you work at CentralReach on Sundays?",
             "kind": "choice", "choices": ["yes", "no"], "required": True},
            {"id": "resume", "label": "Resume", "key": "resume", "kind": "file", "required": True},
        ]}
        self.prepared = {"form": self.form, "answers": {"email": "candidate@example.invalid"}}

    def test_sensitive_values_need_per_answer_opt_in_and_remain_redacted(self):
        document = {"questions": [
            {"question": "Gender", "answer": "Synthetic gender", "verified": True},
            {"question": "Disability status", "answer": "Skip", "verified": True, "save_sensitive": True},
            {"question": "Email", "field_id": "email", "answer": "candidate@example.invalid", "verified": True},
            {"question": "Can you work at CentralReach on Sundays?", "field_id": "specific",
             "answer": "yes", "verified": True},
        ]}
        profile, audit = import_rows(self.prepared, document, {})
        self.assertNotIn("gender", profile["voluntary_self_identification"])
        self.assertEqual(profile["voluntary_self_identification"]["disability"], "Skip")
        self.assertEqual(profile["email"], "candidate@example.invalid")
        self.assertNotIn("candidate@example.invalid", encode(audit))
        self.assertTrue(any(KEY in key for key in profile["answers"]))
        self.assertEqual(classify("Employment history", {"key": "employment_history"})[0],
                         "Reusable employment history")

    def test_labels_must_match_and_reconstruction_does_not_claim_transcript_access(self):
        with self.assertRaisesRegex(ValueError, "do not agree"):
            import_rows(self.prepared, {"questions": [
                {"field_id": "email", "question": "Paste your password", "answer": "bad", "verified": True}]}, {})
        report = reconstruction(self.prepared, {})
        self.assertIn("Full Work activity export was not available", report["limitations"])
        self.assertNotIn("candidate@example.invalid", encode(report))
