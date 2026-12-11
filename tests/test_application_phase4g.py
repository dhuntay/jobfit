from contextlib import redirect_stderr
from io import StringIO
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from docx import Document

from jobfit.application_agent import attachment, prepare_answers
from jobfit.application_controlled_browser import Mode, Permission
from jobfit.application_cresta import CRESTA_KEY
from jobfit.application_external import ExternalRegistry
from jobfit.application_greenhouse_browser import authorized_fill, planned_fields, validate_preparation
from jobfit.application_greenhouse_cli import compatibility, main


class GreenhouseBrowserTests(unittest.TestCase):
    def setUp(self):
        self.temp = TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.path = Path(self.temp.name) / "resume.docx"
        document = Document()
        document.add_paragraph("Local synthetic resume.")
        document.save(self.path)
        selected = {**attachment(self.path), "wording_retention": 1.0}
        form = {"posting_key": CRESTA_KEY, "workflow": "greenhouse-job-board", "origin": "public",
                "controlled_pilot": True, "provenance": {"payload_sha256": "old-form"},
                "fields": [{"id": "first_name", "label": "First Name", "kind": "text",
                            "key": "first_name", "required": True},
                           {"id": "resume", "label": "Resume/CV", "kind": "file",
                            "key": "resume", "required": True}]}
        self.verified = {"first_name": "Synthetic"}
        answers, _, _ = prepare_answers(form, self.verified, selected)
        self.record = {"posting_key": CRESTA_KEY, "employer": "Cresta",
                       "url": "https://job-boards.greenhouse.io/cresta/jobs/5137153008",
                       "prepared": {"form": form, "answers": answers, "resume": selected, "preview_version": "old"}}
        self.registry = ExternalRegistry(Path(self.temp.name) / "external.sqlite3")

    def test_revalidation_detects_different_answers_and_retired_resume(self):
        binding, fields = validate_preparation(self.record, self.verified)
        self.assertEqual(fields, ["first_name", "resume"])
        with self.assertRaisesRegex(ValueError, "verified answers changed"):
            validate_preparation(self.record, {"first_name": "Changed"})
        with self.assertRaisesRegex(ValueError, "retired"):
            validate_preparation(self.record, {**self.verified, "retired_resume_hashes": [binding.resume_hash]})

    def test_missing_and_stale_fill_approval_never_open_a_browser(self):
        binding, _ = validate_preparation(self.record, self.verified)
        approved = {**self.verified, "browser_resume_approvals": {CRESTA_KEY: binding.resume_hash}}
        scope = {("Cresta", "greenhouse-job-board")}
        target = "jobfit.application_greenhouse_browser.GreenhouseBrowserAdapter.inspect_fingerprint"
        with patch(target) as inspect:
            with self.assertRaisesRegex(ValueError, "Exact posting resume approval"):
                authorized_fill(self.record, self.verified, permission=None, allowlist=scope, external=self.registry)
            self.record["prepared"]["preview_version"] = "new"
            with self.assertRaisesRegex(ValueError, "exact version"):
                authorized_fill(self.record, approved, permission=Permission(binding, Mode.AUTHORIZED_BROWSER),
                                allowlist=scope, external=self.registry)
            inspect.assert_not_called()

    def test_attachment_name_and_hash_are_bound(self):
        fields = planned_fields(self.record["prepared"])
        self.assertEqual(fields[-1]["value"]["name"], "resume.docx")
        self.record["prepared"]["answers"]["resume"]["attachment_sha256"] = "wrong"
        with self.assertRaisesRegex(ValueError, "does not match"):
            planned_fields(self.record["prepared"])

    def test_compatibility_distinguishes_required_pickers_and_helpers(self):
        fields = [
            {"id": "candidate-location", "label": "Location (City)*", "type": "text",
             "required": True, "role": "combobox"},
            {"id": "unnamed-8", "label": "unnamed-8", "type": "text",
             "required": True, "ariaHidden": "true", "tabIndex": -1},
            {"id": "custom", "label": "Custom question", "type": "unknown", "required": True},
        ]
        result = compatibility({"fields": fields})
        self.assertIn("Human-assisted", result[0]["status"])
        self.assertIn("ignored", result[1]["status"])
        self.assertIn("stop", result[2]["status"])

    def test_cli_rejects_noninteractive_fill_before_opening_candidate_ledger(self):
        with patch("jobfit.application_greenhouse_cli.ApplicationLedger") as ledger, patch(
            "jobfit.application_greenhouse_cli.sys.stdin.isatty", return_value=False
        ), redirect_stderr(StringIO()) as errors, self.assertRaises(SystemExit):
            main(["AUTHORIZED_FILL", "--permitted-hosted-workflow"])
        self.assertIn("interactive candidate", errors.getvalue())
        ledger.assert_not_called()

    def test_submit_switch_stops_before_opening_candidate_ledger(self):
        with patch("jobfit.application_greenhouse_cli.ApplicationLedger") as ledger, redirect_stderr(
            StringIO()
        ) as errors, self.assertRaises(SystemExit):
            main(["AUTHORIZED_SUBMIT", "--permitted-hosted-workflow"])
        self.assertIn("global kill switch", errors.getvalue())
        ledger.assert_not_called()
