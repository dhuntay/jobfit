from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from jobfit.application_agent import ApplicationLedger
from jobfit.application_controlled_browser import (
    AttemptJournal, Mode, Permission, Preparation, reconcile_live, reserve_live,
)
from jobfit.application_cresta import CRESTA_KEY
from jobfit.application_external import ExternalRegistry
from jobfit.application_greenhouse_cli import main


PREP = Preparation(CRESTA_KEY, "Cresta", "greenhouse-job-board", "form", "resume", "answers", "version")
ALLOW = {(PREP.employer, PREP.workflow)}


class GreenhousePhase4HTests(unittest.TestCase):
    def test_shared_claim_survives_restart_and_blocks_other_ledgers(self):
        with TemporaryDirectory() as directory:
            root = Path(directory)
            external = ExternalRegistry(root / "registry.db")
            primary = AttemptJournal(root / "attempts.db")
            other = AttemptJournal(root / "other.db")
            approval = Permission(PREP, Mode.AUTHORIZED_BROWSER)
            attempt = reserve_live(primary, PREP, permission=approval, allowlist=ALLOW, external=external)
            primary.transition(attempt, "reserved", "dispatching")
            primary.transition(attempt, "dispatching", "uncertain")
            external = ExternalRegistry(external.path)
            ledger = ApplicationLedger(root / "another_ledger.db", read_only=True, external_registry=external.path)
            self.assertEqual(ledger.external_status(CRESTA_KEY)["status"], "RECONCILIATION_REQUIRED")
            with self.assertRaisesRegex(ValueError, "reconciliation"):
                reserve_live(other, PREP, permission=approval, allowlist=ALLOW, external=external)

            journal = AttemptJournal(primary.path)
            receipt = {
                "attempt": attempt, "version": PREP.version, "posting": PREP.posting,
                "form_hash": PREP.form_hash, "resume_hash": PREP.resume_hash, "answer_hash": PREP.answer_hash,
                "http_status": 200, "mode": "live", "confirmation_text": "Thank you for your application.",
                "confirmation_url": "https://job-boards.greenhouse.io/cresta/jobs/5137153008/confirmation",
                "evidence_reference": "a" * 64,
            }
            # This trusted observer and evidence are fixtures in a temporary database.
            for invalid, trusted in (
                ({**receipt, "mode": "simulation"}, True),
                ({**receipt, "form_hash": "old"}, True),
                ({**receipt, "confirmation_url": receipt["confirmation_url"] + "?test=1"}, True),
                (receipt, False),
            ):
                with self.assertRaisesRegex(ValueError, "acceptance evidence"):
                    reconcile_live(journal, external, attempt, invalid, lambda _: trusted)
                self.assertEqual(journal.get(attempt)["state"], "uncertain")

            observed = reconcile_live(journal, external, attempt, receipt, lambda _: True)
            self.assertEqual(journal.get(attempt)["state"], "confirmed")
            self.assertEqual(ledger.external_status(CRESTA_KEY)["status"], "CONTROLLED_SUBMITTED")
            self.assertEqual(reconcile_live(journal, external, attempt, receipt, lambda _: True), observed)
            with self.assertRaisesRegex(ValueError, "reconciliation"):
                reserve_live(other, PREP, permission=approval, allowlist=ALLOW, external=external)

    def test_operator_attestation_cannot_override_unconfirmed_hosted_permission(self):
        with patch("jobfit.application_greenhouse_cli.sys.stdin.isatty", return_value=True), patch(
            "jobfit.application_greenhouse_cli.ApplicationLedger"
        ) as ledger, self.assertRaises(SystemExit):
            main(["AUTHORIZED_FILL", "--permitted-hosted-workflow"])
        ledger.assert_not_called()
