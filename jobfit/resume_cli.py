"""Prepare a local, master-preserving resume draft for one saved job.

Example:
python -m jobfit.resume_cli --url https://jobs.example.invalid/engineering/123
"""
from __future__ import annotations

import argparse
from pathlib import Path
import sqlite3
from .resume_tailor import CATEGORIES, TailoringError, build_draft, load_bank, read_job, write_draft


def run(argv=None) -> int:
    parser = argparse.ArgumentParser(description="Generate review-only job-specific resume draft (no LLM or application)")
    selection = parser.add_mutually_exclusive_group(required=True)
    selection.add_argument("--url", help="Saved posting's employer URL")
    selection.add_argument("--job-id", type=int, help="Saved discovery ID")
    parser.add_argument("--db", type=Path, default=Path("data/discovery.sqlite3"))
    parser.add_argument("--profile", type=Path, default=Path("profile/candidate.json"))
    parser.add_argument("--bank", type=Path, default=Path("profile/resume_bank.json"))
    parser.add_argument("--master", type=Path, default=Path("profile/master_resume.docx"))
    parser.add_argument("--out", type=Path, default=Path("data/applications/drafts"))
    parser.add_argument("--category", choices=CATEGORIES, help="Override the category inferred from the job title")
    parser.add_argument("--dry-run", action="store_true", help="Inspect selected evidence; do not write files")
    args = parser.parse_args(argv)
    try:
        bank, evidence = load_bank(args.bank, args.master, args.profile)
        job = read_job(args.db, job_id=args.job_id, url=args.url)
        draft = build_draft(job, bank, evidence, args.master, category=args.category)
        if args.dry_run:
            print(f"DRY RUN — {job['title']} | {job['company']}")
            for move in draft["moves"]:
                print(move["section"], "—", move["reason"])
            print("Category:", draft["category"])
            print("Copy edits:", len(draft["text_edits"]))
            print("Factual questions:", ", ".join(draft["factual_questions"]))
            print("Undocumented mentions:", ", ".join(draft["mentioned_unverified"]) or "none")
            print("Eligibility review:", ", ".join(x["category"] for x in draft["eligibility_flags"]) or "none detected")
            print("No files changed, no LLM calls, no job applications.")
            return 0
        folder = write_draft(draft, args.out, args.master, args.profile)
    except (TailoringError, FileNotFoundError, OSError, sqlite3.DatabaseError, ValueError, KeyError,
            TypeError) as exc:
        parser.exit(1, f"Resume draft error: {exc}\n")
    print(f"Created review-only master-preserving draft for {job['company']} — {job['title']}")
    print("DOCX:", folder / "resume.docx")
    print("Markdown:", folder / "resume.md")
    print("Review/provenance:", folder / "review.md")
    print("Source data:", folder / "provenance.json")
    print("No LLM calls, database changes, or applications submitted.")
    return 0


if __name__ == "__main__":
    raise SystemExit(run())
