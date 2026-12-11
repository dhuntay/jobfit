"""Run a single monitored job discovery scan and write local Markdown/JSON reports.

python -m jobfit.monitor_cli --sources discovery/sources-expanded.json
"""
import argparse
import csv
from pathlib import Path
import sqlite3

from .job_feed import import_job_feed
from .monitor import MonitorPaths, run_monitor
from .search_profile import load_search_profile, profile_path, resume_text


def run(argv=None):
    parser = argparse.ArgumentParser(description="JobFit daily monitor (no Ollama, no applications)")
    parser.add_argument("--sources", type=Path, default=Path("discovery/sources-expanded.json"))
    parser.add_argument("--db", type=Path, default=Path("data/discovery.sqlite3"))
    parser.add_argument("--profile", type=Path, default=Path("profile/candidate.json"))
    parser.add_argument("--state", type=Path, default=Path("data/monitor-state.json"))
    parser.add_argument("--reports", type=Path, default=Path("data/reports"))
    parser.add_argument("--top", type=int, default=15)
    parser.add_argument("--import-only", action="store_true", help="Import the local feed without contacting job boards")
    args = parser.parse_args(argv)
    paths = MonitorPaths(args.db, args.profile, args.sources, args.state, args.reports)
    imports = args.db.parent / "imports"
    feed_options = {}
    scan_options = {}
    try:
        profile = load_search_profile(profile_path(args.db))
    except (OSError, ValueError) as exc:
        parser.exit(1, f"JobFit search profile: {exc}\n")
    if profile is not None:
        private_text = ""
        master = Path("resume/master_resume.docx")
        try:
            private_text = resume_text(master)
        except FileNotFoundError:
            pass
        except (OSError, ValueError) as exc:
            print(f"Warning: Local resume unavailable for keyword comparison: {exc}")

        def assess_profile(job):
            return profile.assess(job, private_text)

        feed_options = {"assessor": assess_profile, "custom_search": True}
        scan_options = {"search_assessor": assess_profile}
    for extension in ("json", "csv"):
        file = imports / f"job-feed.{extension}"
        try:
            feed = import_job_feed(file, args.db, **feed_options)
        except (OSError, ValueError, csv.Error, sqlite3.Error) as exc:
            failure = str(exc) if isinstance(exc, ValueError) and not isinstance(exc, UnicodeError) else (
                f"Could not read {file.name}. Check that it is a complete, readable UTF-8 file.")
            feed = {"format": extension.upper(), "added": 0, "existing": 0,
                    "rejected": 0, "warnings": [failure]}
        if feed is not None:
            break
    if feed is not None:
        print(f"{feed['format']} job feed: {feed['added']} added, {feed['existing']} already listed, "
              f"{feed['rejected']} rejected")
        for warning in feed["warnings"]:
            print(f"Warning: {feed['format']} job feed: {warning}")
        if feed.get("filtered"):
            print(f"{feed['filtered']} feed listings outside the search profile.")
    if args.import_only:
        if feed is None:
            parser.exit(1, "JobFit feed import: No job-feed.json or job-feed.csv was found.\n")
        return 1 if feed["rejected"] else 0
    try:
        result = run_monitor(paths, top_n=args.top, job_feed=feed, **scan_options)
    except (OSError, RuntimeError, ValueError, KeyError, TypeError, sqlite3.DatabaseError) as exc:
        parser.exit(1, f"JobFit monitor failed: {exc}\n")
    summary = result["report"]["summary"]
    print(f"Sources succeeded: {summary['sources_succeeded']}/{summary['sources_total']}")
    print(f"Retrieved: {summary['postings_retrieved']}; currently shortlisted: {summary['current_shortlisted']}; "
          f"location review: {summary['current_location_reviews']}; new relevant: {summary['new_relevant']}")
    if result["report"]["failed_sources"]:
        for item in result["report"]["failed_sources"]:
            print(f"Warning: {item['source']} failed: {item['error']}")
    print(f"Report: {result['latest_markdown']}")
    print("No LLM calls, notifications, or applications submitted.")
    return 0


if __name__ == "__main__":
    raise SystemExit(run())
