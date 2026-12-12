from contextlib import closing, redirect_stderr
from datetime import datetime, timedelta, timezone
import hashlib
from io import StringIO
import json
import os
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from jobfit.application_agent import ApplicationLedger, DEFAULT_POLICY
from jobfit.application_ats import posting_key
from jobfit.application_auto_cli import main as auto_cli
from jobfit.application_cli import run
from jobfit.application_controlled_browser import AttemptJournal
from jobfit.application_external import ExternalRegistry
from jobfit.discovery import Decision, DiscoveryStore, Job
from jobfit.job_dashboard_data import DashboardData, official_url, source_identity, visible_jobs
from jobfit.job_dashboard_scan import scan_status


class UnifiedDashboardTests(unittest.TestCase):
    def setUp(self):
        temporary = TemporaryDirectory(ignore_cleanup_errors=True)  # SQLite may briefly hold the DB open on Windows.
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve()  # Resolve 8.3 short temp paths (RUNNER~1) on Windows CI.
        self.discovery = DiscoveryStore(self.root / "discovery.sqlite3")
        self.ledger_path = self.root / "applications" / "phase4.sqlite3"
        self.writer = ApplicationLedger(self.ledger_path)
        self.registry = ExternalRegistry(self.ledger_path.with_name("external-submissions.sqlite3"))
        self.dashboard = DashboardData(self.discovery.path, ApplicationLedger(
            self.ledger_path, read_only=True, external_registry=self.registry.path))

    def add_job(self, number, *, company="Example", status="shortlist", score=90, provider="greenhouse", url=None):
        url = url or f"https://job-boards.greenhouse.io/example/jobs/{number}"
        self.discovery.save(Job(provider, "example", company, str(number), "Platform Engineer", "US Remote", "",
                                url, "Kubernetes. Must be a US citizen."), Decision(status, score, "Saved screening"))
        return posting_key(url), url

    def record(self, key, url, receipt, *, trusted=False):
        date = "2026-11-22T08:00:00+00:00"
        with self.writer.transaction() as db:
            ident = db.execute("""INSERT INTO application_records
                (posting_key,discovery_id,employer,title,location,url,state,snapshot,receipt,submitted_at,updated_at)
                VALUES (?,1,'Example','Platform Engineer','US Remote',?,'submitted','{}',?,?,?)""",
                               (key, url, json.dumps(receipt), date, date)).lastrowid
            if trusted:
                db.execute("INSERT INTO application_events(application_id,state,at,note) VALUES(?,?,?,?)",
                           (ident, "submitted", date, "User-authorized hosted submission confirmed by Greenhouse"))
        return ident

    def fingerprints(self):
        return {path: hashlib.sha256(path.read_bytes()).digest()
                for path in (self.ledger_path, self.discovery.path, self.registry.path) if path.is_file()}

    def test_discovery_is_live_without_queue_and_preserves_saved_screening(self):
        low, _ = self.add_job(1, score=80)
        best, _ = self.add_job(2, status="review_location", score=99)
        self.add_job(3, status="skip")
        infosys, _ = self.add_job(4, company="Infosys LLC")
        jobs, errors, history_ok = self.dashboard.load()
        self.assertEqual(errors, [])
        self.assertTrue(history_ok)
        self.assertEqual(list(jobs), [best, infosys, low])
        self.assertEqual(jobs[best].source, "Greenhouse")
        self.assertEqual(jobs[best].listing_timestamp, jobs[best].discovered)
        self.assertEqual(jobs[best].eligibility()[0].category, "citizenship")
        self.assertEqual([row.key for row in visible_jobs(jobs.values(), "To Apply", "example remote",
                                                         "shortlist", "Relevance")], [low])
        newest, _ = self.add_job(5, score=100)
        self.assertIn(newest, self.dashboard.load()[0])
        self.assertFalse(self.ledger_path.with_name("auto-apply-continuous.sqlite3").exists())
        self.assertFalse(self.dashboard.tracking.path.exists())

    def test_manual_open_and_tracking_never_write_original_databases(self):
        key, url = self.add_job(1)
        before = self.fingerprints()
        with patch("jobfit.job_dashboard_data.webbrowser.open", return_value=True) as opened:
            self.dashboard.open_application(key)
            opened.assert_called_once_with(url, new=2)
        self.assertFalse(self.dashboard.tracking.path.exists())
        job = self.dashboard.load()[0][key]
        self.assertEqual(job.status, "To Apply")
        self.dashboard.tracking.save(job, "Applied", "Submitted manually")
        job = self.dashboard.load()[0][key]
        self.assertEqual(job.status, "Applied")
        self.assertTrue(job.applied_at)
        applied_at = job.applied_at
        self.dashboard.tracking.save(job, "Needs Follow-up", "Check email")
        job = self.dashboard.load()[0][key]
        self.assertEqual(job.applied_at, applied_at)
        self.assertEqual(job.tracking["notes"], "Check email")
        self.assertEqual([event["status"] for event in self.dashboard.tracking.events(key)],
                         ["Needs Follow-up", "Applied"])
        with self.assertRaisesRegex(ValueError, "already recorded"):
            self.dashboard.open_application(key)
        self.dashboard.tracking.save(job, "Skipped", "Role closed")
        self.assertEqual(self.dashboard.load()[0][key].status, "Skipped")
        self.assertEqual(self.fingerprints(), before)

    def test_bulk_applied_preserves_notes_and_dates_and_skips_already_applied(self):
        first, _ = self.add_job(1)
        second, _ = self.add_job(2)
        jobs = self.dashboard.load()[0]
        tracking = self.dashboard.tracking
        self.assertEqual(tracking.mark_applied([jobs[first], jobs[second], jobs[second]]), 2)
        jobs = self.dashboard.load()[0]
        applied_at = jobs[first].applied_at
        self.assertTrue(applied_at)
        self.assertEqual(jobs[second].applied_at, applied_at)
        tracking.save(jobs[first], "Needs Follow-up", "Check email")
        jobs = self.dashboard.load()[0]
        self.assertEqual(tracking.mark_applied(jobs.values()), 1)
        updated = self.dashboard.load()[0][first]
        self.assertEqual(updated.status, "Applied")
        self.assertEqual(updated.applied_at, applied_at)
        self.assertEqual(updated.tracking["notes"], "Check email")
        self.assertEqual(len(tracking.events(second)), 1)

    def test_bulk_applied_rolls_back_if_a_job_changed(self):
        first, _ = self.add_job(1)
        second, _ = self.add_job(2)
        jobs = self.dashboard.load()[0]
        tracking = self.dashboard.tracking
        tracking.save(jobs[second], "Skipped", "Changed in another window")
        with self.assertRaisesRegex(ValueError, "changed in another window"):
            tracking.mark_applied([jobs[first], jobs[second]])
        self.assertEqual(self.dashboard.load()[0][first].status, "To Apply")
        self.assertEqual(tracking.events(first), [])
        self.assertEqual(self.dashboard.load()[0][second].status, "Skipped")

    def test_job_resume_link_is_relative_and_independent_of_application_tracking(self):
        first, _ = self.add_job(1)
        second, _ = self.add_job(2)
        folder = self.root / "resume"
        tailored = folder / "Example" / "Tailored Resume.docx"
        tailored.parent.mkdir(parents=True)
        tailored.touch()
        outside = self.root / "Outside.pdf"
        outside.touch()
        dashboard = DashboardData(self.discovery.path, self.dashboard.ledger, resume_folder=folder)
        before = self.fingerprints()
        with self.assertRaisesRegex(ValueError, "inside"):
            dashboard.link_resume(first, outside)
        dashboard.link_resume(first, tailored)
        dashboard.link_resume(second, tailored)

        moved = self.root / "new-project" / "resume"
        moved.parent.mkdir()
        folder.rename(moved)
        dashboard = DashboardData(self.discovery.path, self.dashboard.ledger, resume_folder=moved)
        jobs = dashboard.load()[0]
        self.assertEqual(jobs[first].resume_path, "Example/Tailored Resume.docx")
        self.assertEqual(jobs[second].resume_path, jobs[first].resume_path)
        self.assertEqual(jobs[first].status, "To Apply")
        self.assertEqual(dashboard.tracking.events(first), [])
        linked_file = moved / jobs[first].resume_path
        if os.name == "nt":
            with patch("jobfit.job_dashboard_data.os.startfile") as opened:
                dashboard.open_resume(jobs[first])
                opened.assert_called_once_with(str(linked_file.resolve()))
        else:
            with patch("jobfit.job_dashboard_data.webbrowser.open", return_value=True) as opened:
                dashboard.open_resume(jobs[first])
                opened.assert_called_once_with(linked_file.as_uri())
        linked_file.unlink()
        with self.assertRaisesRegex(ValueError, "missing"):
            dashboard.open_resume(jobs[first])
        self.assertEqual(self.fingerprints(), before)

    def test_receipts_and_reconciliation_holds_keep_their_meanings(self):
        simulation, url = self.add_job(1)
        self.record(simulation, url, {"mode": "simulation", "confirmation": "SIM-001"})
        uncertain, url = self.add_job(2)
        self.record(uncertain, url, {"mode": "live", "submission_source": "ChatGPT Work"})
        verified, url = self.add_job(3)
        ident = self.record(verified, url, {"mode": "live", "workflow": "official Greenhouse hosted form",
                                          "confirmation": "Thank you for your application.",
                                          "confirmation_url": url + "/confirmation",
                                          "resume_sha256": "abc"}, trusted=True)
        self.registry.confirm_observed(self.writer.view(ident))
        external, url = self.add_job(4)
        self.registry.hold({"company": "Example", "title": "Platform Engineer", "url": url})
        before = self.fingerprints()
        jobs, errors, _ = self.dashboard.load()
        self.assertEqual(errors, [])
        self.assertEqual(jobs[simulation].status, "To Apply")
        self.assertEqual(jobs[uncertain].status, "Needs Follow-up")
        self.assertEqual(jobs[external].status, "Needs Follow-up")
        self.assertEqual(jobs[verified].status, "Applied")
        self.assertEqual(jobs[verified].history[0].receipt["resume_sha256"], "abc")
        for key in (verified, uncertain, external):
            self.assertTrue(jobs[key].apply_block)
            with self.assertRaises(ValueError):
                self.dashboard.tracking.save(jobs[key], "To Apply", "")
        self.assertEqual(self.fingerprints(), before)

    def test_official_link_and_duplicate_posting_variants(self):
        key, _ = self.add_job(1, score=96)
        self.add_job(2, score=95, url="https://boards.greenhouse.io/example/jobs/1?gh_src=source")
        aggregate, _ = self.add_job(3, provider="remoteok", status="review_location",
                                    url="https://remoteok.com/remote-jobs/3")
        jobs, _, _ = self.dashboard.load()
        self.assertEqual(list(jobs), [key, aggregate])
        self.assertEqual(jobs[aggregate].apply_block, "Official employer link unavailable.")
        self.assertEqual(official_url("https://user@example.com/apply", "greenhouse"), "")
        self.assertEqual(official_url("file:///tmp/example", "ashby"), "")

    def test_unrelated_database_at_tracking_path_remains_untouched(self):
        path = self.dashboard.tracking.path
        with closing(sqlite3.connect(path)) as db, db:  # closing() actually closes; sqlite3's own context manager only commits.
            db.execute("CREATE TABLE unrelated(x)")
        checksum = path.read_bytes()
        key, _ = self.add_job(1)
        jobs, errors, available = self.dashboard.load()
        self.assertFalse(available)
        self.assertIn("Could not read manual job tracking.", errors)
        with self.assertRaises(ValueError):
            self.dashboard.tracking.save(jobs[key], "Applied", "")
        self.assertEqual(path.read_bytes(), checksum)

    def test_primary_dashboard_uses_configured_discovery_and_read_only_ledger(self):
        with patch("jobfit.application_dashboard.show_dashboard") as show:
            run(["--ledger", str(self.ledger_path), "--discovery", str(self.discovery.path), "dashboard"])
        self.assertEqual(show.call_args.kwargs["discovery"], self.discovery.path)
        self.assertTrue(show.call_args.args[0].read_only)

    def test_existing_local_employer_exclusions_also_apply(self):
        self.writer.configure("policy", {**DEFAULT_POLICY, "blocked_employers": ["Example"]})
        self.add_job(1, company="Example LLC")
        self.add_job(2, company="Another employer")
        self.assertEqual([job.employer for job in self.dashboard.load()[0].values()], ["Another employer"])

    def test_confirmed_controlled_journal_and_fixture_are_distinguished(self):
        live, url = self.add_job(1)
        fixture, _ = self.add_job(2)
        journal = AttemptJournal(self.ledger_path.with_name("controlled-browser.sqlite3"))
        date = "2026-11-22T08:00:00+00:00"
        receipt = {"mode": "live", "posting": live, "attempt": "a", "evidence_reference": "c" * 64,
                   "confirmation_text": "Thank you for your application.", "confirmation_url": url + "/confirmation"}
        with journal.transaction() as db:
            db.executemany("INSERT INTO controlled_attempts VALUES (?,?,?,?,'confirmed',?,?)", [
                ("a", "live", live, "{}", date, json.dumps(receipt)),
                ("b", "fixture", fixture, "{}", date, json.dumps({"receipt": "FIXTURE-b"})),
            ])
        before = journal.path.read_bytes()
        jobs, errors, _ = self.dashboard.load()
        self.assertEqual(errors, [])
        self.assertEqual(jobs[live].status, "Applied")
        self.assertEqual(jobs[fixture].status, "To Apply")
        self.assertEqual(journal.path.read_bytes(), before)

    def test_retired_worker_refuses_to_start_without_touching_queue(self):
        queue = self.root / "old-queue.sqlite3"
        with self.assertRaises(SystemExit), redirect_stderr(StringIO()) as error:
            auto_cli(["--queue", str(queue), "worker", "--once"])
        self.assertIn("AUTO_APPLY is retired", error.getvalue())
        self.assertFalse(queue.exists())

    def test_manual_linkedin_import_records_applied_without_a_receipt(self):
        start = self.fingerprints()
        listing = "https://www.linkedin.com/jobs/view/senior-platform-engineer-1234567890?trackingId=demo"
        values = dict(employer="Example Corp", title="Senior Platform Engineer", location="Charlotte, NC",
                      source_url=listing, employer_url="", status="Applied", notes="Submitted in LinkedIn")
        key = self.dashboard.add_manual(**values)
        jobs, errors, _ = self.dashboard.load()
        self.assertEqual(errors, [])
        job = jobs[key]
        self.assertEqual(job.status, "Applied")
        self.assertTrue(job.applied_at)
        self.assertEqual(job.history, [])
        self.assertEqual(job.listing_url, listing)
        self.assertEqual(job.apply_url, "")
        self.assertEqual(self.dashboard.tracking.events(key)[0]["notes"], "Submitted in LinkedIn")
        with patch("jobfit.job_dashboard_data.webbrowser.open", return_value=True) as opened:
            self.dashboard.open_listing(key)
            opened.assert_called_once_with(listing, new=2)
        values["source_url"] = "https://linkedin.com/jobs/search-results/?currentJobId=1234567890"
        with self.assertRaisesRegex(ValueError, "already in JobFit"):
            self.dashboard.add_manual(**values)
        self.assertEqual(self.fingerprints(), start)

    def test_attach_employer_link_to_existing_aggregate_and_merge_future_discovery(self):
        key, source = self.add_job(1, provider="weworkremotely", status="review_location",
                                   url="https://weworkremotely.com/remote-jobs/example-sre")
        original = self.dashboard.load()[0][key]
        self.dashboard.tracking.save(original, "To Apply", "Existing note")
        employer_url = "https://job-boards.greenhouse.io/example/jobs/99"
        saved_key = self.dashboard.add_manual(employer="Example", title="Platform Engineer", location="US Remote",
                                              source_url=source, employer_url=employer_url, status="Applied", notes="")
        self.assertEqual(saved_key, key)
        with patch("jobfit.job_dashboard_data.webbrowser.open", return_value=True) as opened:
            self.dashboard.open_application(key)
            opened.assert_called_once_with(employer_url, new=2)
        self.add_job(99, score=98)
        jobs, errors, _ = self.dashboard.load()
        self.assertEqual(errors, [])
        self.assertEqual(list(jobs), [key])
        self.assertEqual(jobs[key].listing_url, source)
        self.assertEqual(jobs[key].source, "We Work Remotely")
        self.assertEqual(jobs[key].apply_url, employer_url)
        self.assertEqual(jobs[key].score, 98)
        self.assertEqual(jobs[key].status, "To Apply")
        self.assertEqual(jobs[key].tracking["notes"], "Existing note")

    def test_manual_links_distinguish_ids_and_validate_employer_source(self):
        self.assertNotEqual(source_identity("https://www.indeed.com/viewjob?jk=123"),
                            source_identity("https://www.indeed.com/viewjob?jk=456"))
        self.assertEqual(source_identity("https://www.indeed.com/viewjob?jk=123&utm_source=a"),
                         source_identity("https://www.indeed.com/jobs?vjk=123"))
        employer_url = "https://www.dice.com/job-detail/386406d8-7c39-4d2e-ab1f-86b4b32fc139"
        with self.assertRaisesRegex(ValueError, "original employer"):
            self.dashboard.add_manual(employer="Example", title="Platform Engineer", location="US Remote",
                                      source_url=employer_url, employer_url=employer_url, status="To Apply", notes="")
        self.assertFalse(self.dashboard.tracking.path.exists())

    def test_age_filter_hides_only_old_untracked_discoveries_in_to_apply(self):
        older, _ = self.add_job(1)
        tracked, _ = self.add_job(2)
        newest, _ = self.add_job(3)
        old = (datetime.now(timezone.utc) - timedelta(days=12)).isoformat()
        with self.discovery._connect() as db:
            db.execute("UPDATE discoveries SET first_seen_utc=? WHERE source_job_id IN ('1','2')", (old,))
        self.dashboard.tracking.save(self.dashboard.load()[0][tracked], "To Apply", "Keep")
        jobs = self.dashboard.load()[0].values()
        def keys(view, age):
            return {job.key for job in visible_jobs(jobs, view, "", "Any screening result",
                                                    "Relevance", maximum_age_days=age)}
        self.assertEqual(keys("To Apply", 7), {tracked, newest})
        self.assertEqual(keys("To Apply", None), {older, tracked, newest})
        self.assertEqual(keys("All Jobs", 7), {older, tracked, newest})

    def test_missing_discovery_files_are_normal_before_first_scan(self):
        discovery = self.root / "never-created.sqlite3"
        dashboard = DashboardData(discovery, self.writer)
        key = dashboard.add_manual(
            employer="Example", title="Staff Accountant", location="US Remote",
            source_url="https://www.linkedin.com/jobs/view/1234/", employer_url="",
            status="To Apply", notes="",
        )
        jobs, errors, history_ok = dashboard.load()
        self.assertEqual(jobs[key].status, "To Apply")
        self.assertEqual(errors, [])
        self.assertTrue(history_ok)
        self.assertFalse(discovery.exists())
        summary, _, failures = scan_status(self.root, {})
        self.assertIn("No discovery report yet", summary)
        self.assertEqual(failures, [])

        discovery.write_bytes(b"not a database")
        (self.root / "latest.json").write_text("not JSON", encoding="utf-8")
        self.assertIn("Could not read never-created.sqlite3.", dashboard.load()[1])
        self.assertIn("Could not read the latest discovery report.", scan_status(self.root, {})[2])

    def test_monitor_reports_eastern_schedule_and_failures(self):
        (self.root / "latest.json").write_text(json.dumps({
            "generated_utc": "2026-07-01T12:00:00+00:00",
            "summary": {"new_relevant": 2, "postings_retrieved": 123},
            "failed_sources": [{"source": "greenhouse/foo", "error": "timeout"}],
        }))
        summary, schedule, failures = scan_status(self.root, {
            "next": "2026-07-01T13:00:00+00:00", "last": "2026-07-01T12:00:00+00:00", "result": 1,
        })
        self.assertIn("08:00 AM EDT", summary)
        self.assertIn("2 new relevant", summary)
        self.assertIn("09:00 AM EDT", schedule)
        self.assertIn("greenhouse/foo: timeout", failures)
        self.assertIn("0x00000001", failures[1])


if __name__ == "__main__":
    unittest.main()
