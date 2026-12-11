"""Phase 2D: local, deterministic read-only source monitor with a daily report.

Only reads documented public job-posting APIs; persists discoveries to the existing
SQLite database. No LLM, application submission, or external notification.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import sqlite3
from typing import Any, Callable
import uuid

from .discovery import AGGREGATOR_NAMES, DiscoveryStore, Job, assess, fetch_source, load_sources
from .qualification import rank_saved_jobs, rank_search_results


@dataclass(frozen=True)
class MonitorPaths:
    db: Path
    profile: Path
    sources: Path
    state: Path
    reports_dir: Path


def _key(provider: str, board: str, source_job_id: str) -> str:
    # JSON array encoding avoids ambiguous separator collisions and is stable.
    return json.dumps([provider, board, source_job_id], ensure_ascii=False, separators=(",", ":"))


def _db_identities(db_path: Path) -> dict[int, str]:
    if not db_path.exists():
        return {}
    conn = sqlite3.connect(db_path.resolve().as_uri() + "?mode=ro", uri=True)
    try:
        return {int(row[0]): _key(row[1], row[2], row[3])
                for row in conn.execute("SELECT id, provider, board, source_job_id FROM discoveries")}
    finally:
        conn.close()


def _load_state(path: Path, existing: set[str]) -> set[str]:
    if not path.exists():
        # Baseline preexisting manual scans, so the first automated run doesn't
        # incorrectly report all previously collected jobs as newly discovered.
        return set(existing)
    state = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(state, dict) or state.get("schema") != 1 or not isinstance(state.get("known_jobs"), list):
        raise ValueError("Monitor state is invalid; restore it rather than silently resetting new-job history")
    items = state["known_jobs"]
    if not all(isinstance(x, str) for x in items):
        raise ValueError("Monitor state contains invalid job keys")
    return set(items)


def _atomic_text(path: Path, content: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + "." + uuid.uuid4().hex + ".tmp")
    try:
        with tmp.open("w", encoding="utf-8", newline="\n") as handle:
            handle.write(content)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp, path)
    finally:
        tmp.unlink(missing_ok=True)


def _clean_text(text: str) -> str:
    return str(text).replace("|", "\\|").replace("\n", " ").replace("\r", " ").strip()


def render_markdown(report: dict[str, Any]) -> str:
    summary = report["summary"]
    lines = [
        "# JobFit daily job discovery report",
        "",
        f"Generated (UTC): {report['generated_utc']}",
        "",
        "> Evidence-overlap points are not qualification percentages. Job skills are mentions,",
        "> not necessarily mandatory requirements. Location-review jobs and all eligibility",
        "> requirements still require human verification. No applications were submitted.",
        "",
        "## Scan summary", "",
        f"- Employer sources: {summary['sources_succeeded']} succeeded / {summary['sources_total']} configured",
        f"- Postings retrieved this scan: {summary['postings_retrieved']}",
        f"- Newly discovered and relevant: {summary['new_relevant']}",
        f"- Currently fetched shortlist: {summary['current_shortlisted']}",
        f"- Currently fetched location reviews: {summary['current_location_reviews']}",
        f"- Currently fetched skipped: {summary['current_skipped']}",
        "",
    ]
    if "job_feed" in report:
        feed = report["job_feed"]
        feed_format = feed.get("format", "CSV")
        lines += [f"- {feed_format} job feed: {feed['added']} added, {feed['existing']} already listed, "
                  f"{feed['rejected']} rejected", ""]
        if feed.get("filtered"):
            lines.append(f"- {feed_format} listings outside the search profile: {feed['filtered']}")
        lines.extend(f"- {feed_format} warning: {_clean_text(warning)}" for warning in feed["warnings"])
        lines.append("")
    if report["failed_sources"]:
        lines += ["## Source warnings", ""]
        for item in report["failed_sources"]:
            lines.append(f"- {_clean_text(item['source'])}: {_clean_text(item['error'])}")
        lines.append("")
    lines += ["## New relevant jobs since last monitored run", ""]
    if not report["new_jobs"]:
        lines.append("No new relevant jobs detected in sources fetched successfully on this run.")
    else:
        for job in report["new_jobs"]:
            source = job.get("discovery_source")
            credit = f" · Source: {source}" if source else ""
            lines += [
                f"- **{_clean_text(job['title'])} — {_clean_text(job['company'])}**",
                f"  - Location: {_clean_text(job['location'])} · Status: {_clean_text(job['status'])}",
                f"  - Priority: {job['evidence_priority_points']} points · {_clean_text(job['url'])}{credit}",
            ]
    lines += ["", "## Top currently fetched shortlisted jobs", ""]
    if not report["top_jobs"]:
        lines.append("No shortlisted jobs in successfully fetched sources.")
    else:
        lines += ["| Role | Location | Points | Flags |", "|---|---|---:|---|"]
        for job in report["top_jobs"]:
            issues = [f["category"] for f in job["explicit_eligibility_flags"]]
            if job["seniority_review"]:
                issues.append("seniority review")
            if job["mentioned_but_not_documented"]:
                issues.append("unverified skill mentions")
            label = f"{_clean_text(job['title'])} — {_clean_text(job['company'])}"
            url = job["url"]
            # Include only http/https URLs in Markdown links, otherwise leave plain text.
            name = f"[{label}]({url})" if str(url).startswith(("https://", "http://")) else label
            lines.append(f"| {name} | {_clean_text(job['location'])} | {job['evidence_priority_points']} | {', '.join(issues) or 'Manual review'} |")
    lines += ["", "## Location needs verification", ""]
    if not report["location_review"]:
        lines.append("None in sources fetched successfully on this run.")
    else:
        for job in report["location_review"]:
            source = job.get("discovery_source")
            credit = f" · Source: {source}" if source else ""
            lines.append(f"- {_clean_text(job['title'])} — {_clean_text(job['company'])} ({_clean_text(job['location'])}): {job['url']}{credit}")
    lines += ["", "## Notes", "", "- A saved posting may have closed since the API response; verify at the employer's official posting.",
              "- Failures are reported, not treated as evidence that a job has closed.",
              "- No resume, application, notification, or approval action was performed.", ""]
    return "\n".join(lines)


def run_monitor(paths: MonitorPaths, *, fetcher: Callable[[dict[str, str]], list[Job]] = fetch_source,
                top_n: int = 15, job_feed: dict[str, Any] | None = None,
                search_assessor: Callable[[Job], Any] | None = None) -> dict[str, Any]:
    if not 1 <= top_n <= 100:
        raise ValueError("top_n must be 1..100")
    sources = load_sources(paths.sources)
    if not sources:
        raise ValueError("No job sources configured")
    if search_assessor is None:
        if not paths.profile.is_file():
            raise FileNotFoundError(f"Candidate profile not found: {paths.profile}")
        from .qualification import load_profile
        load_profile(paths.profile)
    assessor = search_assessor or assess
    before = _db_identities(paths.db)
    known = _load_state(paths.state, set(before.values()))
    store = DiscoveryStore(paths.db)
    retrieved: list[Job] = []
    failures: list[dict[str, str]] = []
    succeeded = 0
    decisions: dict[str, str] = {}
    for source in sources:
        display = f"{source['provider']}/{source['board']}"
        try:
            batch = fetcher(source)
            if not isinstance(batch, list):
                raise ValueError("Provider did not return a job list")
            for job in batch:
                if not isinstance(job, Job):
                    raise ValueError("Provider returned an invalid posting")
            for job in batch:
                decision = assessor(job)
                store.save(job, decision)
                if job.title and job.source_job_id and job.url:
                    decisions[_key(job.provider, job.board, job.source_job_id)] = decision.status
            retrieved.extend(batch)
            succeeded += 1
        except (OSError, RuntimeError, ValueError, KeyError, TypeError, sqlite3.DatabaseError) as exc:
            # A source failure is nonfatal when other sources succeed. Do not
            # claim jobs in this source closed or clear the last known state.
            failures.append({"source": display, "error": str(exc)[:240]})
    if succeeded == 0:
        raise RuntimeError("All employer sources failed; no successful report or state update")
    after = _db_identities(paths.db)
    reverse = {key: row_id for row_id, key in after.items()}
    fetched_keys = set(decisions)
    fetched_ids = {reverse[key] for key in fetched_keys if key in reverse}
    new_ids = {reverse[key] for key in fetched_keys - known if key in reverse}
    # Fetch enough candidates to include all currently tracked relevant jobs;
    # filter out old/stale records that were not observed in this scan.
    ranked = (rank_search_results(paths.db) if search_assessor is not None
              else rank_saved_jobs(paths.db, paths.profile, limit=1000))
    current = [x for x in ranked if x["id"] in fetched_ids]
    fetched_sources = {row_id: AGGREGATOR_NAMES.get(json.loads(after[row_id])[0])
                       for row_id in fetched_ids}

    def role_key(job):
        return tuple(" ".join(job[field].casefold().split()) for field in ("company", "title"))

    # Prefer the employer posting in the report while retaining each source record.
    shown_roles = {role_key(job) for job in current if not fetched_sources[job["id"]]}
    visible = []
    for job in current:
        source = fetched_sources[job["id"]]
        if source:
            identity = role_key(job)
            if identity in shown_roles:
                continue
            shown_roles.add(identity)
            job["discovery_source"] = source
        visible.append(job)
    current = visible
    new_jobs = [x for x in current if x["id"] in new_ids]
    new_jobs.sort(key=lambda x: (-x["evidence_priority_points"], x["company"], x["title"]))
    current_shortlist = [x for x in current if x["status"] == "shortlist"]
    location_review = [x for x in current if x["status"] == "review_location"]
    counts = {status: sum(1 for val in decisions.values() if val == status)
              for status in ("shortlist", "review_location", "skip")}
    utc = datetime.now(timezone.utc)
    report = {
        "schema": 1,
        "generated_utc": utc.isoformat(timespec="seconds"),
        "summary": {
            "sources_total": len(sources), "sources_succeeded": succeeded,
            "postings_retrieved": len(retrieved),
            "new_relevant": len(new_jobs),
            "current_shortlisted": len(current_shortlist),
            "current_location_reviews": len(location_review),
            "current_skipped": counts["skip"],
        },
        "failed_sources": failures,
        "new_jobs": new_jobs,
        "top_jobs": current_shortlist[:top_n],
        "location_review": location_review,
    }
    if job_feed is not None:
        report["job_feed"] = job_feed
    # All report and state writes are local; state commits after reports so a
    # crash writing the report won't silently mark unreported jobs as seen.
    suffix = utc.strftime("%Y%m%dT%H%M%S") + f"-{uuid.uuid4().hex[:8]}"
    json_path = paths.reports_dir / f"jobfit-{suffix}.json"
    md_path = paths.reports_dir / f"jobfit-{suffix}.md"
    _atomic_text(json_path, json.dumps(report, ensure_ascii=False, indent=2) + "\n")
    _atomic_text(md_path, render_markdown(report))
    _atomic_text(paths.reports_dir / "latest.json", json.dumps(report, ensure_ascii=False, indent=2) + "\n")
    _atomic_text(paths.reports_dir / "latest.md", render_markdown(report))
    _atomic_text(paths.state, json.dumps({"schema": 1, "known_jobs": sorted(known | set(after.values())),
                                          "last_success_utc": report["generated_utc"]}, indent=2) + "\n")
    return {"report": report, "markdown_path": str(md_path), "json_path": str(json_path),
            "latest_markdown": str(paths.reports_dir / "latest.md")}
