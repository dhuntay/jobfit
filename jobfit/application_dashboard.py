"""Application dashboard entry point and legacy history helpers."""
from datetime import datetime
import json
import sqlite3


VIEWS = ("All Applications", "Pending Approval", "Preparing", "Ready",
         "Simulated Submissions", "Submitted", "Failed", "Blocked")

EMPTY = {
    "All Applications": "No applications in the selected ledgers. Run the application scan to populate the main ledger.",
    "Pending Approval": "No prepared applications are waiting for approval.",
    "Preparing": "No applications are currently preparing.",
    "Ready": "No applications are ready or approved.",
    "Simulated Submissions": "No offline simulation receipts in the selected ledgers.",
    "Submitted": "No confirmed live applications in the selected ledgers. Simulations have their own view.",
    "Failed": "No failed or retryable applications.",
    "Blocked": "No open applications with blockers.",
}


def receipt_mode(row):
    return json.loads(row.get("receipt") or "{}").get("mode")


def matches_view(row, view):
    state = row["state"]
    return {
        "All Applications": True,
        "Pending Approval": state == "needs_review" and not row["blocked"],
        "Preparing": state == "preparing",
        "Ready": state in {"ready", "approved"},
        "Simulated Submissions": state == "submitted" and receipt_mode(row) == "simulation",
        "Submitted": state == "submitted" and receipt_mode(row) == "live",
        "Failed": state in {"failed", "retryable"},
        "Blocked": bool(row["blocked"]) and state in {"needs_review", "failed", "retryable"},
    }[view]


def status_label(row):
    if row.get("external_status") == "RECONCILIATION_REQUIRED" and row["state"] != "submitted":
        return "Reconciliation required"
    if row["state"] == "submitted":
        return {"simulation": "Simulated submission", "live": "Submitted (live)"}.get(
            receipt_mode(row), "Submission unverified") if not json.loads(row.get("receipt") or "{}").get("submission_source") else "Externally submitted"
    if matches_view(row, "Blocked"):
        return "Blocked" if row["state"] == "needs_review" else "Blocked · " + row["state"]
    return row["state"].replace("_", " ").capitalize()


def review_actions(row, writable):
    if not writable or row.get("external_status") or row["state"] not in {"needs_review", "ready", "approved"}:
        return ()
    actions = ["Reject", "Request changes"]
    if row["state"] in {"needs_review", "ready"} and not row["blocked"] and row["has_preview"]:
        actions.insert(0, "Approve simulation")
    return tuple(actions)


def collect_rows(sources, view):
    rows, errors = [], []
    for name, ledger in sources.items():
        if not ledger.path.exists():
            continue
        try:
            for row in ledger.dashboard_rows():
                external = ledger.external_status(row.get("posting_key")) if row.get("posting_key") else None
                if external:
                    row["external_status"] = external["status"]
                    if row["state"] != "submitted":
                        if external["status"] == "EXTERNALLY_SUBMITTED":
                            continue  # The verified source ledger displays the submission.
                        row["state"] = "needs_review"
                        row["blocked"] = True
                if matches_view(row, view):
                    rows.append((name, row))
        except (OSError, sqlite3.Error):
            errors.append(name)
    return sorted(rows, key=lambda item: item[1]["updated_at"], reverse=True), errors


def local_time(value, *, compact=False):
    if not value:
        return "—"
    try:
        timestamp = datetime.fromisoformat(value).astimezone()
        pattern = "%b %d, %Y %I:%M %p" if compact else "%b %d, %Y %I:%M %p %Z"
        return timestamp.strftime(pattern)
    except ValueError:
        return value


def show_dashboard(ledger, archives=(), *, discovery=None):
    from .application_auto_dashboard import show_auto_apply

    return show_auto_apply(None, discovery=discovery, ledger=ledger, archives=archives)
