"""Validate the exact public example through the offline monitor entry point."""
from contextlib import redirect_stdout
from io import StringIO
import json
from pathlib import Path
from shutil import copyfile
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from jobfit.application_agent import ApplicationLedger
from jobfit.job_dashboard_data import DashboardData
from jobfit.job_feed import FEED_COLUMNS
from jobfit.monitor_cli import run


class PublicSampleFeedTests(unittest.TestCase):
    def test_sample_import_repeats_cleanly_without_discovery(self):
        examples = Path(__file__).resolve().parents[1] / "examples"
        records = json.loads((examples / "job-feed.json").read_text(encoding="utf-8"))
        self.assertTrue(all(tuple(entry) == FEED_COLUMNS for entry in records))
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            database = root / "data" / "discovery.sqlite3"
            imports = database.parent / "imports"
            imports.mkdir(parents=True)
            for name in ("search-profile.json", "job-feed.json"):
                copyfile(examples / name, imports / name)
            arguments = ["--db", str(database), "--import-only"]
            output = StringIO()
            with patch("jobfit.monitor_cli.run_monitor") as discovery, redirect_stdout(output):
                self.assertEqual(run(arguments), 0)
                self.assertEqual(run(arguments), 0)
                discovery.assert_not_called()
            self.assertIn("3 added, 0 already listed, 0 rejected", output.getvalue())
            self.assertIn("0 added, 3 already listed, 0 rejected", output.getvalue())
            ledger = ApplicationLedger(database.parent / "applications" / "phase4.sqlite3", read_only=True)
            jobs, issues, _ = DashboardData(database, ledger).load()
            self.assertEqual(len(jobs), 3)
            self.assertTrue(all(item.status == "To Apply" and item.score > 0 for item in jobs.values()))
            self.assertEqual({item.source for item in jobs.values()}, {"LinkedIn", "Dice", "Indeed"})
            self.assertEqual(issues, [])
