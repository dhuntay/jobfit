"""Phase 2E: read archived JobFit monitor reports and alert once per new shortlisted URL.

No job searches, account access, AI calls or application submissions. All state is local.
"""
from __future__ import annotations

from datetime import datetime, timezone
import json
import os
from pathlib import Path
import re
import subprocess
from typing import Any, Callable
from urllib.parse import urlparse
import uuid


class NotificationError(RuntimeError):
    """A notification could not be queued or dispatched reliably."""


from .employer_exclusions import employer_excluded

def _atomic_write(path: Path, content: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = path.with_name(path.name + f".{uuid.uuid4().hex}.tmp")
    try:
        with temp.open("w", encoding="utf-8", newline="\n") as stream:
            stream.write(content)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temp, path)
    finally:
        temp.unlink(missing_ok=True)


def _text(value: Any, maximum: int = 160) -> str:
    cleaned = re.sub(r"\s+", " ", str(value or "")).strip()
    cleaned = "".join(c for c in cleaned if c.isprintable())
    return cleaned[:maximum]


def _valid_public_link(url: Any) -> bool:
    if not isinstance(url, str):
        return False
    parts = urlparse(url.strip())
    # URLs are displayed as text only; do not invoke or visit them here.
    return parts.scheme == "https" and bool(parts.hostname) and not parts.username and not parts.password


def collect_archived_new_jobs(reports_dir: Path) -> list[dict[str, Any]]:
    """Reconstruct the alert queue from durable report archives, never latest.json.

    This ensures a failed desktop delivery is retried even after later scans
    overwrite latest.json with '0 new jobs'. Only actual shortlisted jobs alert.
    """
    jobs: dict[str, dict[str, Any]] = {}
    if not reports_dir.is_dir():
        raise FileNotFoundError(f"Report directory not found: {reports_dir}")
    for file in sorted(reports_dir.glob("jobfit-*.json")):
        try:
            report = json.loads(file.read_text(encoding="utf-8"))
        except (json.JSONDecodeError, UnicodeError) as exc:
            raise NotificationError(f"Cannot read archived report {file.name}: {exc}") from exc
        if not isinstance(report, dict) or report.get("schema") != 1 or not isinstance(report.get("new_jobs"), list):
            raise NotificationError(f"Unexpected archived report structure: {file.name}")
        for raw in report["new_jobs"]:
            if not isinstance(raw, dict):
                raise NotificationError(f"Invalid job in archived report: {file.name}")
            if raw.get("status") != "shortlist" or employer_excluded(raw.get("company")):
                continue
            url = raw.get("url")
            if not _valid_public_link(url):
                raise NotificationError(f"Shortlisted job in {file.name} has an invalid HTTPS URL")
            key = url.strip()
            if key not in jobs:
                jobs[key] = {
                    "url": key,
                    "company": _text(raw.get("company"), 100),
                    "title": _text(raw.get("title"), 140),
                    "location": _text(raw.get("location"), 120),
                    "points": raw.get("evidence_priority_points"),
                    "flags": [str(x.get("category")) for x in raw.get("explicit_eligibility_flags", [])
                              if isinstance(x, dict) and x.get("category")],
                    "seniority_review": bool(raw.get("seniority_review")),
                }
    return list(jobs.values())


def _load_sent(path: Path) -> set[str]:
    if not path.exists():
        return set()
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except json.JSONDecodeError as exc:
        raise NotificationError("Notification state is corrupt; do not reset it silently") from exc
    if not isinstance(data, dict) or data.get("schema") != 1 or not isinstance(data.get("dispatched_urls"), list):
        raise NotificationError("Notification state schema is invalid")
    if not all(isinstance(u, str) and _valid_public_link(u) for u in data["dispatched_urls"]):
        raise NotificationError("Notification state contains an invalid job URL")
    return set(data["dispatched_urls"])


def _save_sent(path: Path, sent: set[str]) -> None:
    _atomic_write(path, json.dumps({
        "schema": 1,
        "dispatched_urls": sorted(sent),
        "updated_utc": datetime.now(timezone.utc).isoformat(timespec="seconds"),
    }, indent=2, ensure_ascii=False) + "\n")


def _markdown(jobs: list[dict[str, Any]]) -> str:
    lines = ["# JobFit new-job notification inbox", "", "Only new shortlisted jobs appear here. Scores are priority points, not qualification percentages.",
             "Location and eligibility must be verified before applying. No applications were submitted.", ""]
    if not jobs:
        lines += ["No pending new shortlisted jobs.", ""]
    for job in jobs:
        # URLs are separate, plain text to avoid Markdown injection from job strings.
        flags = ", ".join(job["flags"]) or "None automatically detected"
        lines += [f"## {_text(job['company'])} — {_text(job['title'])}",
                  f"- Location: {_text(job['location'])}",
                  f"- Evidence priority: {job['points']} points (not a qualification percentage)",
                  f"- Eligibility flags: {flags}",
                  f"- Seniority review: {'Yes' if job['seniority_review'] else 'No'}",
                  f"- Posting: {job['url']}", ""]
    return "\n".join(lines)


def windows_balloon(jobs: list[dict[str, Any]], script: Path) -> None:
    """Best-effort notification in the logged-in Windows user's desktop session.

    Return means Windows accepted the request, not proof it was displayed/seen.
    """
    if os.name != "nt":
        raise NotificationError("Windows desktop notification needs Windows")
    if not script.is_file():
        raise NotificationError(f"Toast script not found: {script}")
    first = jobs[0]
    title = f"JobFit: {len(jobs)} new matching job{'s' if len(jobs) != 1 else ''}"
    message = f"{first['company']} — {first['title']}"
    if len(jobs) > 1:
        message += f" (+{len(jobs)-1} more)"
    message = _text(message + ". Open data\\alerts\\latest.md for links.", 250)
    result = subprocess.run(
        ["powershell.exe", "-NoProfile", "-NonInteractive", "-STA", "-ExecutionPolicy", "Bypass",
         "-File", str(script.resolve()), "-Title", title, "-Message", message],
        capture_output=True, text=True, timeout=25, check=False,
    )
    if result.returncode:
        raise NotificationError(f"Desktop notification failed: {_text(result.stderr or result.stdout, 260)}")


def dispatch(reports_dir: Path, state: Path, inbox: Path, *, mode: str = "toast",
             toast_script: Path | None = None,
             sender: Callable[[list[dict[str, Any]], Path], None] = windows_balloon) -> dict[str, int]:
    """mode: toast, dry-run or baseline. Old reports are baseline on request only."""
    if mode not in {"toast", "dry-run", "baseline"}:
        raise ValueError("Unknown notification mode")
    jobs = collect_archived_new_jobs(reports_dir)
    sent = _load_sent(state)
    pending = [job for job in jobs if job["url"] not in sent]
    if mode == "baseline":
        _save_sent(state, sent | {job["url"] for job in jobs})
        _atomic_write(inbox, _markdown([]))
        return {"known": len(jobs), "pending": 0, "dispatched": 0, "baselined": len(pending)}
    if mode == "dry-run":
        return {"known": len(jobs), "pending": len(pending), "dispatched": 0, "baselined": 0}
    if not pending:
        return {"known": len(jobs), "pending": 0, "dispatched": 0, "baselined": 0}
    if toast_script is None:
        raise ValueError("Windows toast script is required in toast mode")
    # Always save the links before attempting a desktop popup. If dispatch fails,
    # don't acknowledge any jobs; recover from archived JSON on the next run.
    _atomic_write(inbox, _markdown(pending))
    sender(pending, toast_script)
    _save_sent(state, sent | {job["url"] for job in pending})
    return {"known": len(jobs), "pending": len(pending), "dispatched": len(pending), "baselined": 0}
