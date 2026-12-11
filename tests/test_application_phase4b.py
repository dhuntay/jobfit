from pathlib import Path
import json
import subprocess
import tempfile
import unittest

from jobfit.application_agent import answer_binding, prepare_answers
from jobfit.application_ats import greenhouse_form
from jobfit.application_browser import BrowserJournal, run_fixture


KEY = "greenhouse:example:123"


def fixture_response(_):
    return {"id": 123, "questions": [
        {"label": "Email", "required": True, "fields": [{"type": "input_text", "name": "email"}]},
        {"label": "Resume", "required": True, "fields": [{"type": "input_file", "name": "resume"},
                                                        {"type": "textarea", "name": "resume_text"}]},
        {"label": "Can you work this rotation?", "required": True, "fields": [
            {"type": "multi_value_single_select", "name": "question_12", "values": [
                {"value": 1, "label": "Yes"}, {"value": 0, "label": "No"}]}]}],
        "location_questions": [{"label": "Latitude", "required": True,
                                "fields": [{"type": "input_hidden", "name": "latitude"}]}],
        "demographic_questions": {"questions": [{"id": 3, "label": "Voluntary survey", "required": False}]},
        "data_compliance": [{"requires_processing_consent": True, "retention_period": 60}]}


def local_receipt(attempt):
    return {"mode": "simulation", "confirmation": f"SIM-{attempt}", "external_contact": False,
            "invalid_before": True, "dynamic_field_verified": True, "verified": True, "attachment_count": 1}


class PublicFormTests(unittest.TestCase):
    def test_normalize_provenance_and_route_unknown_fields(self):
        form = greenhouse_form(KEY, fixture_response)
        self.assertEqual(form["provenance"]["method"], "GET")
        self.assertEqual(len(form["provenance"]["payload_sha256"]), 64)
        answers, missing, _ = prepare_answers(form, {"email": "fixture@example.invalid"}, {"sha256": "resume"})
        self.assertEqual(set(answers), {"email", "resume"})
        self.assertEqual(set(missing), {"question_12", "latitude", "consent-0-requires_processing_consent"})
        field = next(row for row in form["fields"] if row["id"] == "question_12")
        self.assertEqual(field["choice_labels"], {"1": "Yes", "0": "No"})
        self.assertNotEqual(answer_binding(form, field), answer_binding(
            form, dict(field, choice_labels={"1": "No", "0": "Yes"})))

    def test_host_injection_rejected_before_network(self):
        with self.assertRaises(ValueError):
            greenhouse_form("greenhouse:../example:123", lambda _: self.fail("must not call network"))


class BrowserRecoveryTests(unittest.TestCase):
    def test_duplicate_confirmation_reuses_original_attempt(self):
        with tempfile.TemporaryDirectory() as directory:
            journal = BrowserJournal(directory)

            def runner(args, **_):
                return subprocess.CompletedProcess(args, 0, json.dumps(local_receipt(args[2])), "")

            result = run_fixture(journal, "demo", "node", runner)
            reopened = BrowserJournal(directory)
            self.assertEqual(run_fixture(reopened, "demo", "node", lambda *a, **k: self.fail("duplicate run")),
                             result)

    def test_timeout_blocks_retry_across_restart_and_can_reconcile_receipt(self):
        with tempfile.TemporaryDirectory() as directory:
            journal = BrowserJournal(directory)

            def timeout(args, **_):
                raise subprocess.TimeoutExpired(args, 1)

            with self.assertRaisesRegex(ValueError, "uncertain"):
                run_fixture(journal, "demo", "node", timeout)
            reopened = BrowserJournal(directory)
            row = reopened.show("demo")
            self.assertEqual(row["state"], "uncertain")
            with self.assertRaisesRegex(ValueError, "reconciliation"):
                run_fixture(reopened, "demo", "node", lambda *a, **k: self.fail("uncertain retry"))
            with self.assertRaisesRegex(ValueError, "No local receipt"):
                reopened.reconcile("demo")
            target = Path(directory) / row["attempt"] / "receipt.json"
            target.parent.mkdir()
            target.write_text(json.dumps(local_receipt(row["attempt"])), encoding="utf-8")
            self.assertEqual(reopened.reconcile("demo")["confirmation"], "SIM-" + row["attempt"])
            self.assertEqual(reopened.show("demo")["state"], "confirmed")

    def test_definite_launch_failure_leaves_retryable_record(self):
        with tempfile.TemporaryDirectory() as directory:
            journal = BrowserJournal(directory)
            def missing(*args, **kwargs):
                raise FileNotFoundError
            with self.assertRaisesRegex(ValueError, "safe"):
                run_fixture(journal, "demo", "missing-node", missing)
            self.assertEqual(journal.show("demo")["state"], "retryable")
