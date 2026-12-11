"""Standalone discovery command: python -m jobfit.discovery_cli ..."""
import argparse
import json
from pathlib import Path

from .discovery import Job, DiscoveryStore, assess, fetch_source, load_sources


def parser_factory():
    p = argparse.ArgumentParser(description="Phase 2A read-only job discovery (no Ollama)")
    p.add_argument("--db", type=Path, default=Path("data/discovery.sqlite3"))
    subs = p.add_subparsers(dest="command", required=True)
    demo = subs.add_parser("demo", help="offline demonstration using sample jobs")
    demo.add_argument("--fixture", type=Path, default=Path("examples/discovery-demo.json"))
    scan = subs.add_parser("scan", help="read public ATS listings from configured companies")
    scan.add_argument("--sources", type=Path, default=Path("discovery/sources.json"))
    listing = subs.add_parser("list", help="show saved matching postings")
    listing.add_argument("--all", action="store_true", help="include skipped postings")
    listing.add_argument("--limit", type=int, default=25)
    return p


def run(argv=None) -> int:
    p = parser_factory()
    args = p.parse_args(argv)
    try:
        if args.command == "demo":
            # Never mix the offline demo into the live database by default.
            dbpath = args.db if args.db != Path("data/discovery.sqlite3") else Path("data/discovery-demo.sqlite3")
            store = DiscoveryStore(dbpath)
            example = json.loads(args.fixture.read_text(encoding="utf-8"))
            jobs = [Job(**row) for row in example]
        elif args.command == "scan":
            store = DiscoveryStore(args.db)
            jobs = []
            sources = load_sources(args.sources)
            failed = 0
            for entry in sources:
                try:
                    batch = fetch_source(entry)
                    jobs.extend(batch)
                    print(f"Checked {entry['provider']}/{entry['board']}: {len(batch)} postings")
                except (ValueError, RuntimeError) as exc:
                    failed += 1
                    print(f"Source unavailable: {entry['provider']}/{entry['board']}: {exc}")
            if not sources:
                print("No sources configured. Add documented employer board tokens to discovery/sources.json")
            if failed:
                print(f"Warning: {failed} source(s) failed; existing records were preserved")
        else:
            store = DiscoveryStore(args.db)
            statuses = ("shortlist", "review_location", "skip") if args.all else ("shortlist", "review_location")
            rows = store.list(statuses=statuses, limit=args.limit)
            print(f"Saved postings: {store.count()}; showing {len(rows)}")
            print("Scores show discovery priority, NOT percentage qualification match.")
            for row in rows:
                print(f"[{row['status']}/{row['score']}] {row['title']} | {row['company']} | {row['location']}\n  {row['url']}\n  Why: {row['reason']}")
            return 0
        counts = {"shortlist": 0, "review_location": 0, "skip": 0}
        for job in jobs:
            decision = assess(job)
            counts[decision.status] += 1
            store.save(job, decision)
        print(f"Processed {len(jobs)} postings: {counts['shortlist']} shortlisted, "
              f"{counts['review_location']} location review, {counts['skip']} skipped")
        print(f"SQLite database: {store.path}")
        return 0
    except (OSError, ValueError, KeyError, json.JSONDecodeError) as exc:
        p.exit(1, f"Discovery error: {exc}\n")


if __name__ == "__main__":
    raise SystemExit(run())
