import csv
import json
from contextlib import closing, redirect_stdout
from io import StringIO
from dataclasses import replace
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest.mock import patch

from jobfit.application_agent import ApplicationLedger
from jobfit.discovery import DiscoveryStore, Job, assess
from jobfit.job_dashboard_data import DashboardData, Tracking
from jobfit.job_dashboard_scan import scan_status
from jobfit.job_feed import BASE_FEED_COLUMNS, FEED_COLUMNS, import_job_feed
from jobfit.monitor import MonitorPaths, render_markdown, run_monitor
from jobfit.monitor_cli import run as run_scheduled_scan


class MonitorTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.profile = self.root / "candidate.json"
        self.profile.write_text(json.dumps({"evidence": [
            {"id": "P1", "category": "professional", "claim": "Production Kubernetes and SRE with Terraform and Prometheus."},
            {"id": "L1", "category": "home_lab", "claim": "Grafana home lab."}
        ]}), encoding="utf-8")
        self.sources = self.root / "sources.json"
        self.sources.write_text(json.dumps({"sources": [
            {"provider": "greenhouse", "board": "testboard", "company": "Example"}
        ]}), encoding="utf-8")
        self.paths = MonitorPaths(self.root / "db.sqlite3", self.profile, self.sources,
                                  self.root / "state.json", self.root / "reports")

    @staticmethod
    def job(job_id="1", title="Senior Site Reliability Engineer", location="Remote US", desc="Kubernetes Terraform Prometheus"):
        return Job("greenhouse", "testboard", "Example", job_id, title, location, "remote",
                   f"https://example.org/job/{job_id}", desc)

    def run_jobs(self, *jobs):
        return run_monitor(self.paths, fetcher=lambda source: list(jobs))

    def test_first_run_baselines_existing_manual_scan(self):
        store = DiscoveryStore(self.paths.db)
        store.save(self.job("old"), assess(self.job("old")))
        result = self.run_jobs(self.job("old"), self.job("new"))
        self.assertEqual(result["report"]["summary"]["new_relevant"], 1)
        self.assertEqual([x["url"] for x in result["report"]["new_jobs"]], ["https://example.org/job/new"])
        self.assertEqual(result["report"]["summary"]["current_shortlisted"], 2)

    def test_repeat_same_scan_has_no_new_jobs(self):
        first = self.run_jobs(self.job("1"))
        self.assertEqual(first["report"]["summary"]["new_relevant"], 1)
        second = self.run_jobs(self.job("1"))
        self.assertEqual(second["report"]["summary"]["new_relevant"], 0)
        self.assertTrue((self.paths.reports_dir / "latest.md").exists())
        self.assertTrue((self.paths.reports_dir / "latest.json").exists())
        self.assertEqual(json.loads((self.paths.reports_dir / "latest.json").read_text())["summary"]["new_relevant"], 0)

    def test_aggregate_copy_is_hidden_in_favor_of_an_employer_posting(self):
        direct = self.job()
        duplicate = replace(direct, provider="remoteok", board="devops",
                            url="https://remoteok.com/remote-jobs/remote-copy")
        lead = replace(duplicate, source_job_id="2", company="Other Employer",
                       url="https://remoteok.com/remote-jobs/remote-lead")
        result = self.run_jobs(direct, duplicate, lead)["report"]
        self.assertEqual([row["url"] for row in result["top_jobs"]], [direct.url])
        self.assertEqual([row["url"] for row in result["location_review"]], [lead.url])
        self.assertEqual(result["location_review"][0]["discovery_source"], "Remote OK")
        self.assertIn("Source: Remote OK", render_markdown(result))
        with closing(sqlite3.connect(self.paths.db)) as db:
            self.assertEqual(db.execute("SELECT count(*) FROM discoveries").fetchone()[0], 3)

    def test_new_job_already_in_database_from_manual_scan_since_last_monitor(self):
        self.run_jobs(self.job("1"))
        job2 = self.job("2")
        DiscoveryStore(self.paths.db).save(job2, assess(job2))
        result = self.run_jobs(self.job("1"), job2)
        self.assertEqual(result["report"]["summary"]["new_relevant"], 1)

    def test_location_review_is_not_in_top_shortlist(self):
        jobs = [self.job("u", location="Remote", desc="Kubernetes Terraform")]
        result = self.run_jobs(*jobs)
        self.assertEqual(len(result["report"]["top_jobs"]), 0)
        self.assertEqual(len(result["report"]["location_review"]), 1)
        self.assertEqual(result["report"]["summary"]["new_relevant"], 1)

    def test_source_failure_does_not_pretend_old_posting_is_closed(self):
        self.sources.write_text(json.dumps({"sources": [
            {"provider": "greenhouse", "board": "testboard", "company": "Example"},
            {"provider": "greenhouse", "board": "broken", "company": "Broken"},
        ]}), encoding="utf-8")
        result = run_monitor(self.paths, fetcher=lambda s: [self.job("1")] if s["board"] == "testboard" else (_ for _ in ()).throw(RuntimeError("simulated error")))
        self.assertEqual(len(result["report"]["failed_sources"]), 1)
        self.assertEqual(result["report"]["summary"]["sources_succeeded"], 1)
        self.assertIn("Source warnings", render_markdown(result["report"]))

    def test_all_source_failure_does_not_update_state_or_success_report(self):
        with self.assertRaisesRegex(RuntimeError, "All employer sources failed"):
            run_monitor(self.paths, fetcher=lambda source: (_ for _ in ()).throw(RuntimeError("unavailable")))
        self.assertFalse(self.paths.state.exists())
        self.assertFalse((self.paths.reports_dir / "latest.md").exists())

    def test_invalid_state_does_not_silently_reset_history(self):
        self.paths.state.write_text("not json", encoding="utf-8")
        with self.assertRaises(json.JSONDecodeError):
            self.run_jobs(self.job("1"))

    def test_not_documented_skill_is_not_claimed_as_professional(self):
        result = self.run_jobs(self.job("1", desc="Kubernetes Terraform NVIDIA GPU Operator"))
        job = result["report"]["top_jobs"][0]
        self.assertIn("NVIDIA GPU Operator", job["mentioned_but_not_documented"])
        self.assertFalse(any(x["name"] == "NVIDIA GPU Operator" for x in job["professional_evidence"]))

    def test_no_llm_or_external_application_and_local_files(self):
        result = self.run_jobs(self.job("1"))
        md = (self.paths.reports_dir / "latest.md").read_text(encoding="utf-8")
        self.assertIn("No applications were submitted", md)
        self.assertIn("No resume, application, notification, or approval action", md)
        self.assertTrue(Path(result["json_path"]).is_file())
        self.assertEqual(result["report"]["summary"]["postings_retrieved"], 1)

    def test_connection_closed_windows_temp_delete(self):
        self.run_jobs(self.job("1"))
        # These can be unlinked without PermissionError on Windows.
        self.paths.db.unlink()
        self.assertFalse(self.paths.db.exists())

    def test_skip_not_reported_as_new_relevant(self):
        result = self.run_jobs(self.job("junior", title="Junior Site Reliability Engineer"))
        self.assertEqual(result["report"]["summary"]["new_relevant"], 0)
        self.assertEqual(result["report"]["summary"]["current_skipped"], 1)

    def test_scheduled_entry_point_imports_feed_and_deduplicates_repeat_runs(self):
        feed = self.root / "imports" / "job-feed.csv"
        feed.parent.mkdir()
        direct = "https://jobs.ashbyhq.com/example/efdbb963-ebad-4acf-9476-e612ef51aac0"
        with feed.open("w", encoding="utf-8-sig", newline="") as stream:
            writer = csv.writer(stream)
            writer.writerow(BASE_FEED_COLUMNS)
            writer.writerows([
                ("LinkedIn", "Platform Engineer", "Example", "Charlotte, NC", "https://www.linkedin.com/jobs/view/1234567", direct),
                ("Dice", "Platform Engineer", "Example", "Charlotte, NC", "https://www.dice.com/job-detail/28f192f5-409a-4369-b4ad-a3868eb1513c", direct),
                ("Indeed", "Ansible Automation Engineer", "Example Two", "US Remote", "https://www.indeed.com/viewjob?jk=abc123", ""),
                ("Dice", "Invalid", "Example Two", "", "https://www.linkedin.com/jobs/view/1111111", ""),
            ])
        argv = ["--sources", str(self.sources), "--profile", str(self.profile), "--db", str(self.paths.db),
                "--state", str(self.paths.state), "--reports", str(self.paths.reports_dir)]
        with patch("jobfit.monitor_cli.run_monitor", side_effect=lambda paths, **kwargs:
                   run_monitor(paths, fetcher=lambda source: [self.job()], **kwargs)), redirect_stdout(StringIO()):
            self.assertEqual(run_scheduled_scan(argv), 0)
            report = json.loads((self.paths.reports_dir / "latest.json").read_text(encoding="utf-8"))
            self.assertEqual([report["job_feed"][field] for field in ("added", "existing", "rejected")], [2, 1, 1])
            overview, _, warnings = scan_status(self.paths.reports_dir, {})
            self.assertIn("2 added from CSV", overview)
            self.assertTrue(any("Line 5" in warning for warning in warnings))
            self.assertEqual(run_scheduled_scan(argv), 0)
        rows = Tracking(self.root / "applications" / "manual-job-tracking.sqlite3").read()
        self.assertEqual(set(rows), {"ashby:example:efdbb963-ebad-4acf-9476-e612ef51aac0", "indeed:abc123"})
        self.assertTrue(all(job["status"] == "To Apply" for job in rows.values()))
        report = json.loads((self.paths.reports_dir / "latest.json").read_text(encoding="utf-8"))
        self.assertEqual([report["job_feed"][field] for field in ("added", "existing", "rejected")], [0, 3, 1])

    def test_feed_scoring_and_timestamp_keep_posting_and_application_history(self):
        feed = self.root / "job-feed.csv"
        listing = "https://www.linkedin.com/jobs/view/1234567"
        base = ("LinkedIn", "Ansible Automation Engineer", "Example", "Charlotte, NC", listing, "")
        description = "Manage Ansible playbooks, automation, and infrastructure.\nOperate Kubernetes."
        def write(*rows, headers=FEED_COLUMNS):
            with feed.open("w", encoding="utf-8", newline="") as stream:
                writer = csv.writer(stream)
                writer.writerow(headers)
                writer.writerows(rows)

        ledger = ApplicationLedger(self.root / "applications" / "phase4.sqlite3", read_only=True)
        dashboard = DashboardData(self.paths.db, ledger)
        write((*base, description, "2026-11-30T14:00:00-05:00"))
        self.assertEqual(import_job_feed(feed, self.paths.db)["added"], 1)
        key = "linkedin:1234567"
        job = dashboard.load()[0][key]
        expected = assess(Job("linkedin", "", "Example", key, base[1], base[3], "", listing, description))
        self.assertEqual((job.score, job.screening, job.description), (expected.score, expected.status, description))
        self.assertEqual(job.discovered, "2026-11-30T19:00:00.000000+00:00")
        dashboard.tracking.save(job, "Applied", "Already submitted manually.")
        write((*base, "Train a new engineer.", "2026-11-30T18:00:00Z"),
              (base[0], base[1], base[2], base[3], listing + "89", "", "", "2026-11-30T17:00:00Z"))
        result = import_job_feed(feed, self.paths.db)
        self.assertEqual((result["added"], result["existing"]), (1, 1))
        job = dashboard.load()[0][key]
        self.assertEqual(job.description, description)
        write((*base, "Manage Ansible Tower and GitOps.", "2026-11-30T20:00:00Z"))
        self.assertEqual(import_job_feed(feed, self.paths.db)["existing"], 1)
        job = dashboard.load()[0][key]
        self.assertIn("Tower", job.description)
        self.assertEqual(job.discovered, "2026-11-30T19:00:00.000000+00:00")
        self.assertEqual(job.status, "Applied")
        self.assertEqual(job.tracking["notes"], "Already submitted manually.")
        self.assertEqual(len(dashboard.tracking.events(key)), 2)

    def test_feed_enriches_old_rows_and_reports_invalid_timestamp(self):
        feed = self.root / "job-feed.csv"
        listing = "https://www.indeed.com/viewjob?jk=abcd1234"
        fields = "Indeed,OpenShift Engineer,Example,Remote US," + listing + ","
        feed.write_text(",".join(BASE_FEED_COLUMNS) + "\n" + fields + "\n", encoding="utf-8")
        self.assertEqual(import_job_feed(feed, self.paths.db)["added"], 1)
        ledger = ApplicationLedger(self.root / "applications" / "phase4.sqlite3", read_only=True)
        dashboard = DashboardData(self.paths.db, ledger)
        key = "indeed:abcd1234"
        original = dashboard.load()[0][key]
        self.assertIsNone(original.score)
        feed.write_text(",".join(FEED_COLUMNS) + "\n" + fields + ",Operate OpenShift,2026-11-30T14:00:00Z\n"
                        + fields + ",Operate OpenShift,2026-11-30T14:00:00\n", encoding="utf-8")
        result = import_job_feed(feed, self.paths.db)
        self.assertEqual([result[key] for key in ("added", "existing", "rejected")], [0, 1, 1])
        job = dashboard.load()[0][key]
        self.assertEqual(job.score, 100)
        self.assertEqual(job.discovered, original.discovered)
        self.assertEqual(job.source, "Indeed")
        self.assertEqual(job.listing_timestamp, "2026-11-30T14:00:00.000000+00:00")

    def test_json_feed_preserves_unicode_quotes_multiline_and_long_description(self):
        feed = self.root / "job-feed.json"
        description = (
            '  Résumé of the role — Kubernetes, café, and "quoted text".\n\n'
            'Responsibilities • Build Ansible playbooks.\n'
            'Qualifications ✓ Red Hat OpenShift.\n'
        ) * 1600
        self.assertGreater(len(description), 131072)
        listing = {"source": "LinkedIn", "job_title": "OpenShift Engineer", "company": "Example",
                   "location": "Charlotte, NC", "job_url": "https://www.linkedin.com/jobs/view/1234567",
                   "employer_url": None, "job_description": description, "timestamp": "2026-11-30T19:00:00Z"}
        feed.write_text(json.dumps({"jobs": [listing, {"timestamp": 123}, False]}, ensure_ascii=False), encoding="utf-8")
        result = import_job_feed(feed, self.paths.db)
        self.assertEqual((result["format"], result["added"], result["rejected"]), ("JSON", 1, 2))
        self.assertIn("Job 2: timestamp must be text", result["warnings"][0])
        self.assertIn("Job 3: Expected an object", result["warnings"][1])
        ledger = ApplicationLedger(self.root / "applications" / "phase4.sqlite3", read_only=True)
        job = DashboardData(self.paths.db, ledger).load()[0]["linkedin:1234567"]
        self.assertEqual(job.description, description)
        self.assertEqual(job.score, 100)
        self.assertEqual(job.source, "LinkedIn")
        self.assertEqual(job.listing_timestamp, "2026-11-30T19:00:00.000000+00:00")
        feed.write_text(json.dumps([listing]), encoding="utf-8")
        self.assertEqual(import_job_feed(feed, self.paths.db)["existing"], 1)

    def test_scheduled_feed_prefers_json_and_reports_a_malformed_json_file(self):
        imports = self.root / "imports"
        imports.mkdir()
        (imports / "job-feed.csv").write_text(
            ",".join(BASE_FEED_COLUMNS) + "\nLinkedIn,OpenShift Engineer,CSV Example,Remote US,"
            "https://www.linkedin.com/jobs/view/7654321,\n", encoding="utf-8")
        json_feed = imports / "job-feed.json"
        json_feed.write_text(json.dumps([{"source": "LinkedIn", "job_title": "OpenShift Engineer",
                                          "company": "JSON Example", "job_url":
                                          "https://www.linkedin.com/jobs/view/1234567"}]), encoding="utf-8")
        argv = ["--sources", str(self.sources), "--profile", str(self.profile), "--db", str(self.paths.db),
                "--state", str(self.paths.state), "--reports", str(self.paths.reports_dir)]
        with patch("jobfit.monitor_cli.run_monitor", side_effect=lambda paths, **kwargs:
                   run_monitor(paths, fetcher=lambda source: [self.job()], **kwargs)), redirect_stdout(StringIO()):
            self.assertEqual(run_scheduled_scan(argv), 0)
            overview, _, _ = scan_status(self.paths.reports_dir, {})
            self.assertIn("1 added from JSON", overview)
            json_feed.write_text('[{"source":', encoding="utf-8")
            self.assertEqual(run_scheduled_scan(argv), 0)
            report = json.loads((self.paths.reports_dir / "latest.json").read_text(encoding="utf-8"))
            self.assertEqual(report["summary"]["sources_succeeded"], 1)
            self.assertIn("Invalid job-feed.json", report["job_feed"]["warnings"][0])
        rows = Tracking(self.root / "applications" / "manual-job-tracking.sqlite3").read()
        self.assertEqual(set(rows), {"linkedin:1234567"})

    def test_invalid_feed_does_not_block_discovery(self):
        feed = self.root / "imports" / "job-feed.csv"
        feed.parent.mkdir()
        feed.write_text("wrong,headers\n", encoding="utf-8")
        argv = ["--sources", str(self.sources), "--profile", str(self.profile), "--db", str(self.paths.db),
                "--state", str(self.paths.state), "--reports", str(self.paths.reports_dir)]
        with patch("jobfit.monitor_cli.run_monitor", side_effect=lambda paths, **kwargs:
                   run_monitor(paths, fetcher=lambda source: [self.job()], **kwargs)), redirect_stdout(StringIO()):
            self.assertEqual(run_scheduled_scan(argv), 0)
        report = json.loads((self.paths.reports_dir / "latest.json").read_text(encoding="utf-8"))
        self.assertEqual(report["summary"]["sources_succeeded"], 1)
        self.assertIn("headers do not match", report["job_feed"]["warnings"][0])
        self.assertFalse((self.root / "applications").exists())

    def test_invalid_top_n_before_network(self):
        with self.assertRaisesRegex(ValueError, "top_n"):
            run_monitor(self.paths, top_n=0, fetcher=lambda s: self.fail("should not call"))


if __name__ == "__main__":
    unittest.main()
