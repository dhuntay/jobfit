"""Review explicit eligibility requirements in jobs already discovered.

Usage: python -m jobfit.eligibility_cli --db data/discovery.sqlite3
Read-only. Does not decide eligibility, modify SQLite or apply for jobs.
"""
import argparse
import sqlite3
from pathlib import Path
from .eligibility import assess_saved_shortlist


def run(argv=None) -> int:
    parser = argparse.ArgumentParser(description="Phase 2B — review job eligibility flags (read-only)")
    parser.add_argument("--db", type=Path, default=Path("data/discovery.sqlite3"))
    parser.add_argument("--limit", type=int, default=30)
    args = parser.parse_args(argv)
    try:
        evaluations = assess_saved_shortlist(args.db, args.limit)
    except (OSError, ValueError, sqlite3.DatabaseError) as exc:
        # Keep CLI diagnostics concise without hiding errors from library callers.
        parser.exit(1, f"Eligibility review error: {exc}\n")
    print(f"Reviewed {len(evaluations)} saved postings. Flags identify items for human verification, NOT eligibility decisions.")
    for row, flags in evaluations:
        print(f"\n[{row['status']}/{row['score']}] {row['title']} | {row['company']} | {row['location']}")
        print(f"  {row['url']}")
        if not flags:
            print("  No explicit flags found by these rules — eligibility NOT confirmed.")
        for flag in flags:
            print(f"  CHECK {flag.category}: {flag.label}\n    Evidence: {flag.excerpt}")
    print("\nNo applications submitted. Confirm all required qualifications and restrictions before applying.")
    return 0


if __name__ == "__main__":
    raise SystemExit(run())
