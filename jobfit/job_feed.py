"""Import a local file of listings supplied by an external search agent."""
import csv
from datetime import datetime, timezone
import json
from pathlib import Path
import sqlite3

from .application_agent import ApplicationLedger
from .discovery import Job, assess
from .job_dashboard_data import DashboardData, FeedAssessment, source_identity

BASE_FEED_COLUMNS = ("source", "job_title", "company", "location", "job_url", "employer_url")
FEED_COLUMNS = (*BASE_FEED_COLUMNS, "job_description", "timestamp")
FEED_SOURCES = {"linkedin", "dice", "indeed"}


def feed_timestamp(raw):
    if not raw:
        return ""
    try:
        parsed = datetime.fromisoformat(raw)
        if parsed.utcoffset() is None:
            raise ValueError
        return parsed.astimezone(timezone.utc).isoformat(timespec="microseconds")
    except (ValueError, OverflowError) as exc:
        raise ValueError("Use an ISO 8601 timestamp with a timezone, such as 2026-11-30T14:00:00-05:00.") from exc


def _csv_entries(stream):
    rows = csv.reader(stream, strict=True)
    headers = tuple(next(rows, ()))
    optional = headers[len(BASE_FEED_COLUMNS):]
    if (headers[:len(BASE_FEED_COLUMNS)] != BASE_FEED_COLUMNS or len(set(optional)) != len(optional)
            or not set(optional).issubset(FEED_COLUMNS[len(BASE_FEED_COLUMNS):])):
        raise ValueError("The job feed headers do not match the JobFit CSV template.")
    return [(f"Line {rows.line_num}", dict(zip(headers, row)) if len(row) == len(headers) else None)
            for row in rows if any(field.strip() for field in row)]


def _json_entries(stream):
    try:
        jobs = json.load(stream)
    except json.JSONDecodeError as exc:
        raise ValueError(f"Invalid job-feed.json at line {exc.lineno}, column {exc.colno}: {exc.msg}.") from exc
    if isinstance(jobs, dict):
        jobs = jobs.get("jobs")
    if not isinstance(jobs, list):
        raise ValueError("job-feed.json must contain an array of jobs or an object with a jobs array.")
    return [(f"Job {number}", job) for number, job in enumerate(jobs, 1)]


def import_job_feed(path, discovery_db, *, assessor=assess, custom_search=False):
    """Record new listings for manual review and preserve existing application statuses."""
    feed_format = Path(path).suffix.lower()[1:].upper()
    try:
        stream = Path(path).open(encoding="utf-8-sig", newline="")
    except FileNotFoundError:
        return None
    with stream:
        # Parse the full file before writing so malformed input can be corrected and retried.
        entries = _json_entries(stream) if feed_format == "JSON" else _csv_entries(stream)

    folder = Path(discovery_db).parent / "applications"
    ledger = ApplicationLedger(folder / "phase4.sqlite3", read_only=True,
                               external_registry=folder / "external-submissions.sqlite3")
    archives = [*sorted(folder.glob("phase4-demo-*/ledger.sqlite3")),
                folder / "phase4d-review.sqlite3", folder / "phase4f-cresta.sqlite3"]
    dashboard = DashboardData(discovery_db, ledger, archives)
    result = {"format": feed_format, "added": 0, "existing": 0, "rejected": 0, "warnings": []}
    for label, row in entries:
        try:
            if not isinstance(row, dict):
                if feed_format == "JSON":
                    raise ValueError("Expected an object with job fields.")
                raise ValueError("Expected one value per CSV column.")
            fields = {}
            for field in FEED_COLUMNS:
                value = row.get(field)
                if value is not None and not isinstance(value, str):
                    raise ValueError(f"{field} must be text or null.")
                fields[field] = value or ""
            source, title, company, location, job_url, employer_url = (
                fields[field].strip() for field in BASE_FEED_COLUMNS)
            description = fields["job_description"]
            discovered = feed_timestamp(fields["timestamp"].strip())
            source = source.casefold()
            posting = source_identity(job_url)
            if source not in FEED_SOURCES or not posting.startswith(source + ":"):
                raise ValueError("Use an individual LinkedIn, Dice, or Indeed job link matching the source field.")
            assessment = None
            if description.strip() or custom_search:
                decision = assessor(Job(source, "", company, posting, title, location, "",
                                        job_url, description))
                if custom_search and decision.status == "skip":
                    result["filtered"] = result.get("filtered", 0) + 1
                    continue
                assessment = FeedAssessment(discovered, description, decision)
            key = dashboard.add_manual(employer=company, title=title, location=location, source_url=job_url,
                                       employer_url=employer_url, status="To Apply", notes="", skip_existing=True,
                                       discovered=discovered, feed_assessment=assessment,
                                       refresh_feed_score=custom_search)
            result["existing" if key is None else "added"] += 1
        except (ValueError, sqlite3.Error, OSError) as exc:
            result["rejected"] += 1
            if len(result["warnings"]) < 10:
                message = str(exc) if isinstance(exc, ValueError) else "Job history could not be saved."
                result["warnings"].append(f"{label}: {message}")
    return result
