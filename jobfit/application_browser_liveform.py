"""Local preparation adapter for allowlisted read-only ATS pages."""
from contextlib import closing
from datetime import datetime, timedelta, timezone
import hashlib
import json
import os
from pathlib import Path
import sqlite3
import subprocess
from urllib.parse import urlsplit

from .application_ats import posting_key, validate_form


SCRIPT = Path(__file__).resolve().parent.parent / "scripts/jobfit-browser-inspect.cjs"
SUPPORTED = {"greenhouse", "lever", "lever-eu", "ashby"}
CAPABILITIES = "Read-only rendered fields; local preparation only; no live transport"
STANDARD = {
    "first_name": "first_name", "last_name": "last_name", "email": "email",
    "phone": "phone", "resume": "resume", "name": "name",
    "firstName": "first_name", "lastName": "last_name",
    "_systemfield_name": "name", "_systemfield_email": "email",
    "_systemfield_phone": "phone", "_systemfield_resume": "resume",
}


class BrowserInspectionError(ValueError):
    pass


def browser_url(url):
    key = posting_key(url)
    provider, *rest = key.split(":")
    if provider not in SUPPORTED:
        raise BrowserInspectionError("Unsupported ATS requires manual review at the original posting URL")
    board, ident = rest
    if provider == "greenhouse":
        return key, f"https://job-boards.greenhouse.io/{board}/jobs/{ident}"
    board = urlsplit(url).path.strip("/").split("/")[0]
    host = {"lever": "jobs.lever.co", "lever-eu": "jobs.eu.lever.co", "ashby": "jobs.ashbyhq.com"}[provider]
    return key, f"https://{host}/{board}/{ident}/apply"


def normalize_browser(key, url, observed):
    if observed.get("barrier"):
        raise BrowserInspectionError(str(observed["barrier"])[:180])
    provider = key.split(":")[0]
    raw = observed.get("fields")
    if not isinstance(raw, list) or not raw or len(raw) > 150:
        raise BrowserInspectionError("Browser returned no supported application schema")
    fields, ids = [], set()
    for index, row in enumerate(raw):
        typ = row["type"]
        ident = row["id"]
        label = row["label"]
        kind = ({"text": "text", "email": "text", "tel": "text", "textarea": "text",
                 "select": "choice", "radio": "choice", "checkbox": "consent", "file": "file"}
                .get(typ, "unsupported"))
        candidate_key = STANDARD.get(ident)
        expected_labels = {
            "first_name": {"first name", "given name"}, "last_name": {"last name", "family name"},
            "name": {"name", "full name"}, "phone": {"phone", "phone number", "mobile phone"},
            "email": {"email", "email address"}, "resume": {"resume", "resume/cv", "resume / cv", "cv"},
        }
        # Require a matching visible label and a compatible control, not just a familiar name.
        clean_label = label.casefold().rstrip(" *:✱∗＊")
        if candidate_key and (clean_label not in expected_labels[candidate_key]
                              or kind != ("file" if candidate_key == "resume" else "text")):
            candidate_key = None
        if ident in ids or not row.get("visible") or row.get("disabled") or ident.startswith("unnamed-"):
            kind, candidate_key = "unsupported", None
        if ident in ids:
            ident = f"duplicate-{index}"
        ids.add(ident)
        options = {item["value"]: item["label"] for item in row.get("options", [])}
        fields.append({"id": ident, "label": label, "kind": kind, "required": bool(row["required"]),
                       "key": candidate_key, "source_type": typ, "choices": list(options), "choice_labels": options,
                       "visible": bool(row.get("visible")), "disabled": bool(row.get("disabled")),
                       "accept": row.get("accept")})
    if not any(field["key"] == "email" for field in fields):
        raise BrowserInspectionError("Rendered controls could not be verified as an application form")
    if observed.get("multiStep"):
        fields.append({"id": "jobfit-next-step", "label": "Additional application steps need manual inspection",
                       "kind": "unsupported", "required": True})
    fingerprint = hashlib.sha256(json.dumps(fields, ensure_ascii=False, sort_keys=True).encode()).hexdigest()
    return validate_form({"posting_key": key, "origin": "public", "workflow": f"{provider}-browser-v1",
        "fields": fields, "provenance": {"schema": 1, "method": "browser-dom", "source": url,
            "observed_at": datetime.now(timezone.utc).isoformat(), "payload_sha256": fingerprint,
            "provider": provider, "capabilities": CAPABILITIES, "multi_step": bool(observed.get("multiStep"))}}, key)


def observe_browser(url, *, node="node", runner=subprocess.run):
    key, canonical = browser_url(url)
    # Never pass the candidate profile, ledger or resume to the browser process.
    environment = {key: value for key, value in os.environ.items()
                   if key.upper() in {"PATH", "SYSTEMROOT", "WINDIR", "TEMP", "TMP", "USERPROFILE",
                                     "LOCALAPPDATA", "APPDATA", "PROGRAMFILES", "PROGRAMFILES(X86)",
                                     "PLAYWRIGHT_BROWSERS_PATH", "JOBFIT_PLAYWRIGHT_MODULE",
                                     "JOBFIT_BROWSER_EXECUTABLE"}}
    try:
        process = runner([node, str(SCRIPT), canonical], env=environment, capture_output=True,
                         encoding="utf-8", timeout=30, check=False)
        if process.returncode:
            raise BrowserInspectionError("Browser could not inspect this public form; review manually")
        return key, canonical, json.loads(process.stdout)
    except (OSError, subprocess.TimeoutExpired, json.JSONDecodeError, KeyError, TypeError) as exc:
        raise BrowserInspectionError("Public browser unavailable or timed out; no data entered") from exc


def inspect_browser(url, *, node="node", runner=subprocess.run):
    try:
        return normalize_browser(*observe_browser(url, node=node, runner=runner))
    except (KeyError, TypeError) as exc:
        raise BrowserInspectionError("Public browser returned an invalid form schema") from exc


def reserve_inspection(ledger_path, employer, key):
    """Durable per-ledger, per-employer budget. Reservation precedes browser launch."""
    path = Path(ledger_path).with_suffix(".browser-budget.sqlite3")
    current = datetime.now(timezone.utc)
    with closing(sqlite3.connect(path, timeout=10)) as db, db:
        db.execute("BEGIN IMMEDIATE")
        db.execute("""CREATE TABLE IF NOT EXISTS inspections
                   (employer TEXT NOT NULL, posting TEXT NOT NULL, at TEXT NOT NULL)""")
        since = (current - timedelta(days=1)).isoformat()
        db.execute("DELETE FROM inspections WHERE at < ?", (since,))
        count, last = db.execute("SELECT count(*), max(at) FROM inspections WHERE employer=?",
                                 (employer.casefold(),)).fetchone()
        posting_count = db.execute("SELECT count(*) FROM inspections WHERE posting=?", (key,)).fetchone()[0]
        if count >= 4 or posting_count >= 2 or (last and current - datetime.fromisoformat(last) < timedelta(seconds=60)):
            return False
        db.execute("INSERT INTO inspections VALUES (?, ?, ?)", (employer.casefold(), key, current.isoformat()))
        return True
