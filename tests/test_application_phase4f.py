from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock, patch

from jobfit.application_ats import greenhouse_form
from jobfit.application_controlled_browser import (
    AttemptJournal, Mode, Permission, Preparation, dispatch_live, reserve_live, run_browser_write, run_fixture,
    validate_mode, verify_hosted,
)
from jobfit.application_external import ExternalRegistry


PREP = Preparation("greenhouse:cresta:5137153008", "Cresta", "greenhouse-job-board",
                   "schema-hash", "resume-hash", "answer-hash", "version")
ALLOW = {("Cresta", "greenhouse-job-board")}


class ControlledBrowserTests(unittest.TestCase):
    def test_exact_approval_required_for_fill_and_final_remains_disabled(self):
        class Adapter:
            def inspect_fingerprint(self):
                return "schema-hash"
            def fill_verified(self, binding):
                return binding
        with self.assertRaisesRegex(ValueError, "Explicit permission"):
            run_browser_write(Mode.AUTHORIZED_BROWSER, PREP, allowlist=ALLOW, adapter=Adapter())
        permission = Permission(PREP, Mode.AUTHORIZED_BROWSER)
        self.assertEqual(run_browser_write(Mode.AUTHORIZED_BROWSER, PREP, allowlist=ALLOW,
                                           permission=permission, adapter=Adapter()), PREP)
        adapter = Adapter()
        adapter.inspect_fingerprint = lambda: "changed"
        with self.assertRaisesRegex(ValueError, "form changed"):
            run_browser_write(Mode.AUTHORIZED_BROWSER, PREP, allowlist=ALLOW, permission=permission, adapter=adapter)
        with self.assertRaisesRegex(ValueError, "disabled"):
            validate_mode(Mode.FINAL_SUBMISSION, PREP, allowlist=ALLOW, attempt="a", final_enabled=True,
                          permission=Permission(PREP, Mode.FINAL_SUBMISSION, "a"))

    def test_fixture_receipt_and_repeat_are_separate_from_live(self):
        with TemporaryDirectory() as folder:
            journal = AttemptJournal(Path(folder) / "journal.sqlite3")
            receipt = run_fixture(journal, PREP, lambda token: {
                "attempt": token, "version": PREP.version, "receipt": "FIXTURE-" + token,
                "external_contact": False, "validated": True})
            reopened = AttemptJournal(journal.path)
            self.assertEqual(receipt, run_fixture(reopened, PREP, self.fail))
            active = reopened.latest(PREP.posting)
            self.assertEqual([(entry["namespace"], entry["state"]) for entry in active], [("fixture", "confirmed")])

    def test_uncertain_attempt_blocks_retry_and_url_only_receipt(self):
        with TemporaryDirectory() as folder:
            root = Path(folder)
            journal = AttemptJournal(root / "journal.sqlite3")
            external = ExternalRegistry(root / "registry.sqlite3")
            token = reserve_live(journal, PREP, permission=Permission(PREP, Mode.AUTHORIZED_BROWSER),
                                 allowlist=ALLOW, external=external)
            journal.transition(token, "reserved", "dispatching")
            journal.transition(token, "dispatching", "uncertain")
            reopened = AttemptJournal(journal.path)
            with self.assertRaisesRegex(ValueError, "reconciliation"):
                reserve_live(reopened, PREP, permission=Permission(PREP, Mode.AUTHORIZED_BROWSER),
                             allowlist=ALLOW, external=external)
            evidence = {"attempt": token, "version": PREP.version, "posting": PREP.posting,
                        "confirmation_url": "https://example.invalid/confirmation"}
            with self.assertRaisesRegex(ValueError, "URL alone"):
                reopened.reconcile(token, evidence, lambda row, observed: verify_hosted(row, observed, lambda _: True))
            self.assertEqual(reopened.get(token)["state"], "uncertain")

    def test_external_hold_and_installed_blacklist_are_enforced(self):
        with TemporaryDirectory() as folder:
            root = Path(folder)
            journal = AttemptJournal(root / "journal.sqlite3")
            registry = ExternalRegistry(root / "external.sqlite3")
            registry.hold({"company": "Cresta", "title": "SRE",
                           "url": "https://job-boards.greenhouse.io/cresta/jobs/5137153008"})
            with self.assertRaisesRegex(ValueError, "External submission"):
                run_fixture(journal, PREP, self.fail, external=registry)

    def test_live_dispatch_timeout_holds_attempt_without_second_adapter_call(self):
        with TemporaryDirectory() as folder:
            root = Path(folder)
            journal = AttemptJournal(root / "attempts.sqlite3")
            registry = ExternalRegistry(root / "external.sqlite3")
            token = reserve_live(journal, PREP, permission=Permission(PREP, Mode.AUTHORIZED_BROWSER),
                                 allowlist=ALLOW, external=registry)
            adapter = Mock()
            adapter.inspect_fingerprint.return_value = PREP.form_hash
            adapter.submit_once.side_effect = TimeoutError
            options = dict(permission=Permission(PREP, Mode.FINAL_SUBMISSION, token), attempt=token,
                           allowlist=ALLOW, external=registry, final_enabled=True, adapter=adapter)
            with patch("jobfit.application_controlled_browser.LIVE_KILL_SWITCH", False):
                with self.assertRaisesRegex(ValueError, "Reconcile; do not retry"):
                    dispatch_live(journal, PREP, **options)
                reopened = AttemptJournal(journal.path)
                self.assertEqual(reopened.get(token)["state"], "uncertain")
                with self.assertRaisesRegex(ValueError, "reserved live attempt"):
                    dispatch_live(reopened, PREP, **options)
            adapter.submit_once.assert_called_once_with(PREP, token)

    def test_null_compliance_is_absent_not_required(self):
        result = greenhouse_form(PREP.posting, lambda _: {
            "id": 5137153008, "compliance": None,
            "questions": [{"label": "Email", "required": True,
                           "fields": [{"name": "email", "type": "input_text"}]}]})
        self.assertEqual([field["id"] for field in result["fields"]], ["email"])
