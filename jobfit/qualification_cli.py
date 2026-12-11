"""Rank saved jobs from profile evidence, offline and read-only.

python -m jobfit.qualification_cli --db data/discovery.sqlite3 --limit 20
python -m jobfit.qualification_cli --format json > data/qualification-report.json
"""
import argparse
import json
from pathlib import Path
import sqlite3

from .qualification import rank_saved_jobs


def _show(items, limit=10):
    if not items:
        return "None"
    return ", ".join(f"{x['name']} ({'/'.join(x['evidence_ids'][:2])})" for x in items[:limit])


def run(argv=None) -> int:
    parser = argparse.ArgumentParser(description="Phase 2C: rank saved jobs against documented profile evidence")
    parser.add_argument("--db", type=Path, default=Path("data/discovery.sqlite3"))
    parser.add_argument("--profile", type=Path, default=Path("profile/candidate.json"))
    parser.add_argument("--limit", type=int, default=30)
    parser.add_argument("--format", choices=("text", "json"), default="text")
    args = parser.parse_args(argv)
    try:
        jobs = rank_saved_jobs(args.db, args.profile, args.limit)
    except (OSError, ValueError, KeyError, TypeError, sqlite3.DatabaseError, json.JSONDecodeError) as exc:
        parser.exit(1, f"Qualification report error: {exc}\n")
    if args.format == "json":
        print(json.dumps({"message": "Evidence overlap only, not qualification or eligibility confirmation",
                          "jobs": jobs}, indent=2, ensure_ascii=False))
        return 0
    print(f"Ranked {len(jobs)} saved postings using existing profile evidence; no Ollama calls.")
    print("Priority points are NOT a qualification percentage. Job technologies are mentions, NOT verified requirements.")
    for i, job in enumerate(jobs, 1):
        print(f"\n#{i} [priority {job['evidence_priority_points']} pts | discovery {job['discovery_score']}] "
              f"{job['title']} | {job['company']} | {job['location']}")
        print(f"  {job['url']}")
        print(f"  Professional evidence overlap: {_show(job['professional_evidence'])}")
        if job["personal_project_evidence"]:
            print(f"  Home lab / personal projects ONLY: {_show(job['personal_project_evidence'])}")
        if job["listed_credentials_unverified"]:
            print(f"  Credential listed, validity unverified: {_show(job['listed_credentials_unverified'])}")
        if job["mentioned_but_not_documented"]:
            print("  Mentioned, not documented in profile: " + ", ".join(job["mentioned_but_not_documented"][:12]))
        if job["explicit_eligibility_flags"]:
            print("  CHECK eligibility separately: " + ", ".join(x["category"] for x in job["explicit_eligibility_flags"]))
        if job["seniority_review"]:
            print("  CHECK principal/staff-level scope and leadership expectations")
    print("\nNo database changes or applications submitted. Review original postings before applying.")
    return 0


if __name__ == "__main__":
    raise SystemExit(run())
