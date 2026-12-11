"""Display monitor reports and query the existing Windows task read-only."""
from datetime import timezone
import json
import os
from pathlib import Path
import subprocess
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from .job_dashboard_data import timestamp

TASK = "JobFit Profile Preview Discovery"
SCHEDULER_QUERY = r"""
$ErrorActionPreference = 'Stop'
$task = Get-ScheduledTask -TaskName 'JobFit Profile Preview Discovery' -TaskPath '\'
$info = $task | Get-ScheduledTaskInfo
function Format-TaskTime($time) {
    if ($null -ne $time -and $time.Year -ge 2000) { $time.ToUniversalTime().ToString('o') }
}
@{last = (Format-TaskTime $info.LastRunTime); next = (Format-TaskTime $info.NextRunTime);
  result = [long]$info.LastTaskResult; state = $task.State.ToString()} | ConvertTo-Json -Compress
"""


def eastern(value, *, date_only=False):
    time = timestamp(value)
    if time.year == 1:
        return "—"
    try:
        time = time.astimezone(ZoneInfo("America/New_York"))
    except ZoneInfoNotFoundError:
        time = time.astimezone(timezone.utc)
    return time.strftime("%b %d, %Y" if date_only else "%b %d, %Y %I:%M %p %Z")


def scheduler_info():
    if os.name != "nt":
        return {}, "Windows Task Scheduler is unavailable on this computer."
    try:
        result = subprocess.run(
            ["powershell.exe", "-NoProfile", "-NonInteractive", "-Command", SCHEDULER_QUERY],
            capture_output=True, text=True, timeout=10, check=True, creationflags=subprocess.CREATE_NO_WINDOW)
        return json.loads(result.stdout), ""
    except (OSError, ValueError, subprocess.SubprocessError):
        return {}, f"Could not read the Windows task “{TASK}”."


def scan_status(reports_dir, task, task_error=""):
    report_path = Path(reports_dir) / "latest.json"
    try:
        report = json.loads(report_path.read_text(encoding="utf-8-sig"))
        latest = eastern(report["generated_utc"])
        summary = report["summary"]
        new = summary["new_relevant"]
        retrieved = summary["postings_retrieved"]
        overview = f"Latest discovery report  {latest}  ·  {new} new relevant  ·  {retrieved} postings retrieved"
        failures = [f"{item['source']}: {item['error']}" for item in report.get("failed_sources", [])]
        feed = report.get("job_feed")
        if feed is not None:
            feed_format = feed.get("format", "CSV")
            overview += f"  ·  {feed['added']} added from {feed_format}"
            failures.extend(f"{feed_format} job feed: {warning}" for warning in feed["warnings"])
    except FileNotFoundError:
        overview = "No discovery report yet. Imported jobs can appear in To Apply."
        failures = []
    except (OSError, ValueError, KeyError, TypeError):
        overview, failures = "Latest discovery report  Unavailable", ["Could not read the latest discovery report."]
    if task.get("next"):
        next_run = eastern(task["next"])
    elif task.get("state") == "Disabled":
        next_run = "Task disabled"
    elif task:
        next_run = "None reported"
    else:
        next_run = "Unavailable"
    schedule = f"Next scheduled run  {next_run}"
    if task.get("last"):
        schedule += f"  ·  Last task run  {eastern(task['last'])}"
    if task.get("state") == "Running":
        schedule += "  ·  Running"
    code = task.get("result")
    if task.get("last") and code not in (None, 0, 0x41301):
        failures.append(f"The last scheduled discovery/notification run returned 0x{code & 0xffffffff:08X}.")
    if task_error:
        failures.append(task_error)
    return overview, schedule, failures
