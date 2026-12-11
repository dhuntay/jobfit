import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from jobfit.application_agent import ApplicationLedger, attachment
from jobfit.application_pilot import PILOT_KEY, pilot_form
from jobfit.application_pilot_fixture import synthetic_config
from jobfit.application_pilot_journal import BeforeDispatchError, PilotJournal


OFFICIAL = "https://job-boards.greenhouse.io/centralreach/jobs/4407401009"


def schema(browser_hash="dom"):
    fields = [{"id": key, "kind": kind, "label": label, "required": req, "key": mapped,
               "choices": ["1", "0"] if kind == "choice" else []}
              for key, kind, label, req, mapped in (
        ("email", "text", "Email", True, "email"),
        ("location", "text", "Location", True, None),
        ("resume", "file", "Resume/CV", False, "resume"),
        ("question_7600123009", "text", "LinkedIn Profile", True, None),
        ("question_7600125009", "choice", "Work authorization", True, None),
        ("question_7710594009", "choice", "Roper affiliation", True, None),
    )]
    public = {"posting_key": PILOT_KEY, "origin": "public", "workflow": "greenhouse-job-board"}
    api = dict(public, fields=fields, provenance={"source": "api", "payload_sha256": "api-hash"})
    dom = dict(public, fields=[{"label": "Country*"}], provenance={
        "method": "browser-dom", "source": OFFICIAL, "payload_sha256": browser_hash,
        "observed_at": "2026-11-22T15:00:00+00:00", "provider": "greenhouse", "capabilities": "read-only",
    })
    return pilot_form(api, dom)


def receipt(attempt, version):
    return {"attempt": attempt, "application_version": version, "mode": "simulation", "external_contact": False,
            "confirmation": "PILOT-SIM-" + version, "required_validation": True,
            "conditional_location": True, "synthetic_attachment": True}


class PilotReadinessTests(unittest.TestCase):
    def test_pilot_preserves_both_sources_and_builds_synthetic_fixture(self):
        first = schema()
        second = schema("changed")
        self.assertNotEqual(first["provenance"]["payload_sha256"], second["provenance"]["payload_sha256"])
        fixture = synthetic_config(first, "version")
        self.assertEqual(fixture["fields"][0]["id"], "pilot-country")
        self.assertTrue(any(field["kind"] == "file" for field in fixture["fields"]))
        self.assertNotIn("prepared", fixture)

    def test_acknowledgment_is_local_and_cannot_apply_to_a_new_form(self):
        with TemporaryDirectory() as folder:
            ledger = ApplicationLedger(Path(folder) / "ledger.sqlite3", crypt=lambda data, **_: data)
            resume_path = Path(folder) / "synthetic.pdf"
            resume_path.write_bytes(b"%PDF-1.5 mock resume")
            resume = attachment(resume_path)
            job = {"id": 32, "url": OFFICIAL, "company": "CentralReach", "title": "Senior SRE",
                   "location": "Remote, US", "revision_sha256": "rev"}
            qualification = {"discovery_score": 100, "evidence_priority_points": 88, "professional_evidence": [{}],
                             "mentioned_but_not_documented": [], "seniority_review": False,
                             "explicit_eligibility_flags": []}
            ident = ledger.adopt(job, PILOT_KEY, qualification)
            contact = {"email": "synthetic@example.invalid"}
            ledger.prepare(ident, job, qualification, schema(), resume, contact)
            record = ledger.view(ident)
            summary = json.loads(record["snapshot"])["pilot_readiness"]
            self.assertNotIn(contact["email"], record["snapshot"])
            ledger.acknowledge_pilot(ident, summary["application_version"])
            self.assertEqual(ledger.view(ident)["state"], "needs_review")
            self.assertIn("no dispatch authorization", ledger.view(ident)["events"][-1]["note"])
            ledger.prepare(ident, job, qualification, schema("changed"), resume, contact)
            with self.assertRaisesRegex(ValueError, "version changed"):
                ledger.acknowledge_pilot(ident, summary["application_version"])
            self.assertIsNone(ledger.view(ident)["receipt"])


class JournalTests(unittest.TestCase):
    def test_reconciliation_and_global_duplicate_control_across_restart(self):
        with TemporaryDirectory() as folder:
            path = Path(folder) / "journal.sqlite3"
            journal = PilotJournal(path)
            with self.assertRaisesRegex(ValueError, "disabled"):
                journal.dispatch(mode="live", posting=PILOT_KEY, version="a", transport=self.fail)
            self.assertEqual(journal.history(PILOT_KEY), [])
            def timeout(_):
                raise TimeoutError
            with self.assertRaisesRegex(ValueError, "uncertain"):
                journal.dispatch(mode="fixture", posting=PILOT_KEY, version="a", transport=timeout)
            journal = PilotJournal(path)
            with self.assertRaisesRegex(ValueError, "unresolved"):
                journal.dispatch(mode="fixture", posting=PILOT_KEY, version="b", transport=self.fail)
            attempt = journal.history(PILOT_KEY)[0]["attempt"]
            with self.assertRaisesRegex(ValueError, "exact"):
                journal.reconcile_fixture(PILOT_KEY, receipt(attempt, "wrong"))
            expected = journal.reconcile_fixture(PILOT_KEY, receipt(attempt, "a"))
            self.assertEqual(journal.dispatch(mode="fixture", posting=PILOT_KEY, version="a",
                                              transport=self.fail), expected)

    def test_definite_failure_keeps_history_and_allows_new_explicit_attempt(self):
        with TemporaryDirectory() as folder:
            journal = PilotJournal(Path(folder) / "journal.sqlite3")
            def fail_before(_):
                raise BeforeDispatchError
            with self.assertRaises(BeforeDispatchError):
                journal.dispatch(mode="fixture", posting=PILOT_KEY, version="a", transport=fail_before)
            journal.dispatch(mode="fixture", posting=PILOT_KEY, version="a", transport=lambda token: receipt(token, "a"))
            self.assertEqual({row["state"] for row in journal.history(PILOT_KEY)},
                             {"failed_before_dispatch", "confirmed"})
