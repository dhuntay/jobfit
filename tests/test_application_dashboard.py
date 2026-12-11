import hashlib
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from jobfit.application_agent import ApplicationLedger
from jobfit.application_dashboard import VIEWS, collect_rows, matches_view, review_actions, status_label


class DashboardTests(unittest.TestCase):
    def test_views_separate_simulations_live_submissions_and_blockers(self):
        cases = [
            ({"state": "submitted", "receipt": '{"mode":"simulation"}', "blocked": 0}, "Simulated Submissions"),
            ({"state": "submitted", "receipt": '{"mode":"live"}', "blocked": 0}, "Submitted"),
            ({"state": "needs_review", "blocked": 0}, "Pending Approval"),
            ({"state": "needs_review", "blocked": 1}, "Blocked"),
            ({"state": "preparing", "blocked": 0}, "Preparing"),
            ({"state": "approved", "blocked": 0}, "Ready"),
            ({"state": "failed", "blocked": 0}, "Failed"),
        ]
        for row, expected in cases:
            with self.subTest(expected=expected):
                self.assertEqual([view for view in VIEWS if matches_view(row, view)],
                                 ["All Applications", expected])
        self.assertEqual(status_label(cases[0][0]), "Simulated submission")
        self.assertEqual(status_label({"state": "submitted"}), "Submission unverified")

    def test_archived_rows_are_listed_without_writing_the_database(self):
        with TemporaryDirectory() as folder:
            path = Path(folder) / "ledger.sqlite3"
            writer = ApplicationLedger(path)
            with writer.transaction() as db:
                db.execute("""INSERT INTO application_records
                    (posting_key,discovery_id,employer,title,location,url,state,snapshot,receipt,updated_at)
                    VALUES (?,?,?,?,?,?,?,?,?,?)""",
                    ("greenhouse:test:1", 1, "Example", "SRE", "US", "https://example.com/",
                     "submitted", '{"evidence_priority_points":88}', '{"mode":"simulation","confirmation":"SIM-001"}',
                     "2026-11-22T08:00:00+00:00"))
            before = hashlib.sha256(path.read_bytes()).digest()
            archived = ApplicationLedger(path, read_only=True)
            missing_path = path.with_name("missing.sqlite3")
            missing = ApplicationLedger(missing_path, read_only=True)
            rows, errors = collect_rows({"Main": missing, "Demo": archived}, "Simulated Submissions")
            self.assertEqual(errors, [])
            self.assertEqual(rows[0][1]["employer"], "Example")
            self.assertIn("SIM-001", archived.view(1)["receipt"])
            self.assertEqual(review_actions(rows[0][1], False), ())
            self.assertFalse(missing_path.exists())
            self.assertEqual(hashlib.sha256(path.read_bytes()).digest(), before)

    def test_approve_requires_prepared_unblocked_writable_record(self):
        row = {"state": "needs_review", "blocked": 0, "has_preview": 1}
        self.assertIn("Approve simulation", review_actions(row, True))
        self.assertNotIn("Approve simulation", review_actions(dict(row, blocked=1), True))
        self.assertNotIn("Approve simulation", review_actions(dict(row, has_preview=0), True))
        self.assertEqual(review_actions(row, False), ())
