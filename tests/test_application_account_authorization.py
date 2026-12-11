from datetime import datetime, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock, patch

from jobfit.application_accounts import AccountReview, AccountVault, open_account
from jobfit.application_auto import AutoQueue, DEFAULT, policy_digest


def protect_fixture(value, *, decrypt=False):
    return bytes(byte ^ 85 for byte in value)


def portal():
    adapter = Mock()
    adapter.account_scope.return_value = ("https://example.invalid", "employer-tenant")
    adapter.registration_permission.return_value = True
    adapter.lookup_account.return_value = "absent"
    adapter.registration_barrier.return_value = None
    adapter.register.return_value = "signed_in"
    adapter.sign_in.return_value = "signed_in"
    return adapter


class StandingAuthorizationTests(unittest.TestCase):
    def test_grant_is_revocable_and_cannot_expand_or_run_without_scope(self):
        with TemporaryDirectory() as folder:
            queue = AutoQueue(Path(folder) / "queue.db")
            queue.grant_standing(policy_digest(DEFAULT), register_accounts=True)
            status = queue.status()
            self.assertTrue(status["standing_authorized"])
            self.assertTrue(status["account_registration_authorized"])
            self.assertEqual(status["approved_scope_count"], 0)
            self.assertIsNone(queue.claim_next(permitted_transport_available=True))
            with self.assertRaisesRegex(ValueError, "exact current policy"):
                queue.grant_standing("other")
            queue.configure({**DEFAULT, "start": "09:00"})
            self.assertFalse(queue.status()["standing_authorized"])
            queue.grant_standing(queue.status()["policy_sha256"])
            queue.revoke()
            self.assertFalse(queue.status()["standing_authorized"])
            self.assertTrue(queue.status()["stopped"])

    def test_standing_approval_covers_a_new_job_without_a_pilot(self):
        with TemporaryDirectory() as folder:
            queue = AutoQueue(Path(folder) / "queue.db")
            scope = {"employer": "Example", "title": "SRE", "location": "Remote US",
                     "workflow": "fixture", "resume_sha256": "a" * 64}
            policy = {**DEFAULT, "scope": [scope]}
            queue.configure(policy)
            now = datetime(2026, 11, 22, 15, tzinfo=timezone.utc)
            with patch("jobfit.application_auto.current_time", return_value=now):
                queue.grant_standing(policy_digest(policy), register_accounts=True)
                with queue.transaction() as db:
                    db.execute("""INSERT INTO opportunities VALUES
                        ('example:1',1,'Example','SRE','Remote US','https://example.invalid/apply','rev',10,
                        'QUEUED','ready','{}',?,NULL,NULL,NULL,?)""", (now.isoformat(), now.isoformat()))
                self.assertIsNone(queue.claim_next())
                job, lease, active = queue.claim_next(permitted_transport_available=True)
                queue.check_account(job, lease, active)
                queue.set_stopped(True)
                with self.assertRaisesRegex(ValueError, "blocked dispatch"):
                    queue.check_account(job, lease, active)


class AccountVaultTests(unittest.TestCase):
    def test_reuses_account_and_keeps_tenants_separate(self):
        with TemporaryDirectory() as folder:
            vault = AccountVault(Path(folder) / "vault.db", crypt=protect_fixture)
            adapter = portal()
            guard = Mock()
            email = "candidate@example.invalid"
            open_account(adapter, vault, "Example", email, guard=guard)
            password = adapter.register.call_args.args[0]["password"]
            open_account(adapter, vault, "Example", email, guard=guard)
            adapter.register.assert_called_once()
            adapter.sign_in.assert_called_once()
            self.assertNotIn(password.encode(), vault.path.read_bytes())
            adapter.account_scope.return_value = ("https://example.invalid", "other-tenant")
            open_account(adapter, vault, "Other", email, guard=guard)
            self.assertNotEqual(password, adapter.register.call_args.args[0]["password"])

    def test_unverified_account_and_human_barriers_never_register(self):
        with TemporaryDirectory() as folder:
            vault = AccountVault(Path(folder) / "vault.db", crypt=protect_fixture)
            adapter = portal()
            adapter.registration_barrier.return_value = "CAPTCHA"
            with self.assertRaises(AccountReview):
                open_account(adapter, vault, "Example", "candidate@example.invalid", guard=Mock())
            adapter.register.assert_not_called()
            adapter.registration_barrier.return_value = None
            adapter.lookup_account.return_value = "unknown"
            with self.assertRaises(AccountReview):
                open_account(adapter, vault, "Example", "candidate@example.invalid", guard=Mock())
            adapter.register.assert_not_called()

    def test_email_pending_resumes_without_registering_again(self):
        with TemporaryDirectory() as folder:
            vault = AccountVault(Path(folder) / "vault.db", crypt=protect_fixture)
            adapter = portal()
            adapter.register.return_value = "email_pending"
            email = "candidate@example.invalid"
            with self.assertRaisesRegex(AccountReview, "verification email"):
                open_account(adapter, vault, "Example", email, guard=Mock())
            verifier = Mock()
            verifier.verify.return_value = True
            open_account(adapter, vault, "Example", email, guard=Mock(), verifier=verifier)
            adapter.register.assert_called_once()
            verifier.verify.assert_called_once_with(adapter, email)
