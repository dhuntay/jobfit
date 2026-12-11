from datetime import datetime, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock, patch

from jobfit.application_auto import AutoQueue, DEFAULT, ReviewRequired, classify, clock_window, policy_digest
from jobfit.application_controlled_browser import Preparation
from jobfit.application_external import ExternalRegistry


PILOT = "greenhouse:cresta:5137153008"
QUAL = {"evidence_priority_points": 82, "professional_evidence": [1], "explicit_eligibility_flags": []}
RESUME = "a" * 64
SCOPE = {"employer": "Cresta", "title": "Senior SRE", "location": "Remote US",
         "workflow": "greenhouse-job-board", "resume_sha256": RESUME}


def listing(key, ident, seen):
    return {"id": ident, "company": SCOPE["employer"], "title": SCOPE["title"], "location": SCOPE["location"],
            "url": f"https://job-boards.greenhouse.io/cresta/jobs/{ident}",
            "revision_sha256": "rev", "first_seen_utc": seen}, key, QUAL


def adapter(key):
    instance = Mock()
    instance.load_eligible_preparation.return_value = Preparation(
        key, "Cresta", "greenhouse-job-board", "form", RESUME, "answers", "version")
    return instance


class ContinuousAutoApplyTests(unittest.TestCase):
    def setUp(self):
        folder = TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.queue = AutoQueue(Path(folder.name) / "queue.db")
        self.registry = ExternalRegistry(Path(folder.name) / "registry.db")
        self.policy = {**DEFAULT, "scope": [SCOPE], "pilot": PILOT}
        self.queue.configure(self.policy)

    def test_intake_2_then_0_then_1_without_threshold_and_resume_verified_answer(self):
        rows = [listing(PILOT, 1, "2026-11-22T13:00:00+00:00"),
                listing("greenhouse:cresta:2", 2, "2026-11-22T13:00:00+00:00"),
                listing("greenhouse:cresta:3", 3, "2026-11-22T15:00:00+00:00")]
        adapters = {key: adapter(key) for _, key, _ in rows}
        adapters[rows[1][1]].load_eligible_preparation.side_effect = ReviewRequired("Required question pending")
        self.queue.sync(rows[:2], self.registry, transports=adapters)
        self.assertEqual(len(self.queue.status()["jobs"]), 2)
        self.assertEqual(self.queue.status()["counts"]["NEEDS_REVIEW"], 1)
        self.queue.sync(rows[:2], self.registry, transports=adapters)
        self.assertEqual(len(self.queue.status()["jobs"]), 2)
        self.queue.sync(rows, self.registry, transports=adapters)
        self.assertEqual(len(self.queue.status()["jobs"]), 3)
        self.assertEqual(self.queue.status()["counts"]["QUEUED"], 2)
        adapters[rows[1][1]].load_eligible_preparation.side_effect = None
        self.queue.sync(rows, self.registry, transports=adapters)
        self.assertEqual(self.queue.status()["counts"]["QUEUED"], 3)

    def test_approval_stop_and_restart(self):
        self.queue.sync([listing(PILOT, 1, "2026-11-22T13:00:00+00:00")], self.registry,
                        transports={PILOT: adapter(PILOT)})
        digest = policy_digest(self.policy)
        with self.assertRaisesRegex(ValueError, "Live switch"):
            self.queue.authorize(digest, pilot=True, transports={PILOT: adapter(PILOT)})
        at = datetime(2026, 11, 22, 15, tzinfo=timezone.utc)
        with patch("jobfit.application_launch_gate.LIVE_KILL_SWITCH", False), patch(
            "jobfit.application_auto.current_time", return_value=at
        ) as clock:
            with self.assertRaisesRegex(ValueError, "real pilot"):
                self.queue.authorize(digest, transports={PILOT: adapter(PILOT)})
            self.queue.authorize(digest, pilot=True, transports={PILOT: adapter(PILOT)})
            self.queue.set_stopped(True)
            self.assertIsNone(self.queue.claim_next())
            self.queue.set_stopped(False)
            self.assertIsNotNone(self.queue.claim_next())
            clock.return_value = datetime(2026, 11, 22, 16, tzinfo=timezone.utc)
            restarted = AutoQueue(self.queue.path)
            self.assertIsNone(restarted.claim_next())
            self.assertEqual(restarted.status()["counts"]["RECONCILIATION_REQUIRED"], 1)

    def test_eastern_window_changes_offset_with_dst(self):
        for month, opening in ((1, 13), (7, 12)):
            self.assertFalse(clock_window(self.policy, datetime(2026, month, 12, opening - 1, 59,
                                                               tzinfo=timezone.utc)))
            self.assertTrue(clock_window(self.policy, datetime(2026, month, 12, opening,
                                                               tzinfo=timezone.utc)))
        self.assertFalse(clock_window(self.policy, datetime(2026, 7, 13, 0, tzinfo=timezone.utc)))

    def test_verified_citizenship_does_not_reopen_known_question(self):
        job, key, _ = listing(PILOT, 1, "2026-11-22T13:00:00+00:00")
        requirement = {**QUAL, "explicit_eligibility_flags": [
            {"category": "citizenship", "excerpt": "U.S. citizenship required"}]}
        self.assertEqual(classify(job, key, requirement, self.registry, self.policy, {})[0], "NEEDS_REVIEW")
        self.assertEqual(classify(job, key, requirement, self.registry, self.policy, {},
                                  verified={"us_citizen": "Yes"})[0], "UNSUPPORTED")
