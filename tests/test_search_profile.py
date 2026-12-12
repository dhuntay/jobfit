from contextlib import closing, redirect_stdout
from io import StringIO
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
import sqlite3
from unittest.mock import patch
from zipfile import ZipFile

from jobfit.discovery import Job
from jobfit.monitor import run_monitor
from jobfit.monitor_cli import run
from jobfit.search_profile import SearchProfile, import_resume, load_search_profile, profile_path, resume_text, save_search_profile


class SearchProfileTests(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory(ignore_cleanup_errors=True)  # SQLite may briefly hold the DB open on Windows.
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name).resolve()  # Resolve 8.3 short temp paths (RUNNER~1) on Windows CI.
        self.db = self.root / "data/discovery.sqlite3"
        self.settings = profile_path(self.db)
        self.profile = SearchProfile.parse({
            "schema_version": 1, "target_titles": ["Staff Accountant"],
            "keywords": ["GAAP", "reconciliations"], "locations": ["Charlotte"],
            "work_modes": ["hybrid"], "exclude_keywords": ["seasonal"],
        })

    def test_profile_round_trip_and_optional_resume_text(self):
        save_search_profile(self.settings, self.profile)
        self.assertEqual(load_search_profile(self.settings), self.profile)
        self.assertNotIn("resume_text", json.loads(self.settings.read_text(encoding="utf-8")))
        shared = SearchProfile.parse({
            "schema_version": 1, "keywords": ["GAAP"], "resume_text": "Shared accounting experience",
        })
        save_search_profile(self.settings, shared)
        self.assertEqual(load_search_profile(self.settings).resume_text, "Shared accounting experience")
        save_search_profile(self.settings, self.profile)
        self.assertNotIn("resume_text", self.settings.read_text(encoding="utf-8"))

    def test_resume_copy_stays_private_and_bad_file_does_not_replace_it(self):
        selected = self.root / "candidate.docx"
        with ZipFile(selected, "w") as file:
            file.writestr("word/document.xml",
                          '<w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main">'
                          '<w:body><w:p><w:r><w:t>Performed reconciliations.</w:t></w:r></w:p></w:body></w:document>')
        master = self.root / "resume/master_resume.docx"
        import_resume(selected, master)
        bad = self.root / "bad.docx"
        bad.write_text("not a document", encoding="utf-8")
        with self.assertRaises(ValueError):
            import_resume(bad, master)
        self.assertEqual(resume_text(master), "Performed reconciliations.")
        self.assertFalse(self.settings.exists())

    def test_cli_uses_one_profile_for_employer_and_feed_without_legacy_profile(self):
        save_search_profile(self.settings, self.profile)
        good = Job("greenhouse", "test", "Employer", "1", "Staff Accountant",
                   "Charlotte, NC", "Hybrid", "https://job-boards.greenhouse.io/test/jobs/1", "GAAP reconciliations.")
        unrelated = Job("greenhouse", "test", "Employer", "2", "OpenShift Platform Engineer",
                        "Charlotte, NC", "Hybrid", "https://job-boards.greenhouse.io/test/jobs/2", "Ansible.")
        feed = [
            {"source": "LinkedIn", "job_title": title, "company": "Feed", "location": "Charlotte, NC (Hybrid)",
             "job_url": f"https://www.linkedin.com/jobs/view/{number}/", "job_description": "GAAP",
             "timestamp": "2026-12-11T09:42:00-05:00"}
            for number, title in [(1234, "Staff Accountant"), (1235, "OpenShift Platform Engineer")]
        ]
        self.settings.with_name("job-feed.json").write_text(json.dumps(feed), encoding="utf-8")
        sources = self.root / "sources.json"
        sources.write_text('{"sources":[{"provider":"greenhouse","board":"test","company":"Employer"}]}', encoding="utf-8")
        reports = self.root / "reports"
        args = ["--db", str(self.db), "--sources", str(sources), "--state", str(self.root / "state.json"),
                "--reports", str(reports), "--profile", str(self.root / "absent.json")]
        with patch("jobfit.monitor_cli.run_monitor", side_effect=lambda paths, **kwargs: run_monitor(
                paths, fetcher=lambda _source: [good, unrelated], **kwargs)), redirect_stdout(StringIO()):
            self.assertEqual(run(args), 0)
            report = json.loads((reports / "latest.json").read_text(encoding="utf-8"))
            self.assertEqual([job["title"] for job in report["top_jobs"]], ["Staff Accountant"])
            self.assertEqual(report["job_feed"]["added"], 1)
            self.assertEqual(report["job_feed"]["filtered"], 1)
            tracker = self.db.parent / "applications/manual-job-tracking.sqlite3"
            with closing(sqlite3.connect(tracker)) as conn, conn:  # closing() actually closes; sqlite3's own context manager only commits.
                self.assertEqual(conn.execute("SELECT feed_score FROM manual_feed_assessments").fetchone()[0], 70)
                conn.execute("UPDATE manual_jobs SET status = 'Applied'")
            save_search_profile(self.settings, SearchProfile(target_titles=("Staff Accountant",)))
            self.assertEqual(run(args), 0)
            self.assertEqual(json.loads((reports / "latest.json").read_text(encoding="utf-8"))["job_feed"]["existing"], 1)
            with closing(sqlite3.connect(tracker)) as conn, conn:  # closing() actually closes; sqlite3's own context manager only commits.
                self.assertEqual(conn.execute("SELECT feed_score FROM manual_feed_assessments").fetchone()[0], 65)
                self.assertEqual(conn.execute("SELECT status FROM manual_jobs").fetchone()[0], "Applied")
