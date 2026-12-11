"""Operate the Phase 4 application queue. All submissions are simulated."""
from __future__ import annotations

import argparse
import json
import sys
from getpass import getpass
from pathlib import Path
import sqlite3
import time
from datetime import datetime, timezone
from urllib.error import URLError

from .application_agent import ApplicationLedger, STATES, read_shortlist, select_resume
from .application_ats import greenhouse_form
from .application_browser_liveform import BrowserInspectionError, inspect_browser, reserve_inspection
from .resume_tailor import load_bank

ROOT_DB = Path("data/discovery.sqlite3")
PROFILE = Path("profile/candidate.json")
MASTER = Path("profile/master_resume.docx")
BANK = Path("profile/resume_bank.json")


def load_json(path):
    return json.loads(path.read_text(encoding="utf-8-sig"))


def contact_profile():
    bank, _ = load_bank(BANK, MASTER, PROFILE)
    return {key: bank["candidate"][key] for key in ("name", "email", "phone")}


def choose_attachment(job, profile, explicit, form):
    resume = select_resume(job, profile, explicit)
    if resume is None or form["origin"] != "public":
        return resume
    # A PDF is not comparable through the approved DOCX preservation check.
    path = Path(resume["path"])
    if path.suffix.lower() != ".docx":
        return None
    from docx import Document
    from .resume_tailor import _wording_retention
    master = Document(MASTER)
    selected = Document(path)
    retention = _wording_retention(master, selected)
    if retention < 0.90:
        return None
    return dict(resume, wording_retention=retention, validation="docx_wording_retention_verified")


def ingest(ledger, args, *, hold=False):
    forms = {}
    if hold and args.fixture_dir:
        for path in args.fixture_dir.glob("*.json"):
            form = load_json(path)
            if form.get("origin") != "fixture" or form["posting_key"] in forms:
                raise ValueError("Worker requires unique local fixture forms")
            forms[form["posting_key"]] = form
    inspect_public = hold and args.inspect_greenhouse
    permitted = {employer.casefold() for employer in args.browser_employer} if hold else set()
    denied = {employer.casefold() for employer in ledger.setting("policy")["blocked_employers"]} if permitted else set()
    contact = contact_profile() if forms or inspect_public or permitted else {}
    profile = ledger.setting("verified") if forms or inspect_public or permitted else {}
    public_remaining = args.public_limit if inspect_public else 0
    browser_remaining = args.public_limit if permitted else 0
    added = []
    for job, key, qualification in read_shortlist(args.discovery, args.profile, limit=args.limit):
        if ledger.external_status(key):
            continue
        ident = ledger.adopt(job, key, qualification)
        if hold:
            record = ledger.view(ident)
            form = forms.get(key)
            if (form is None and browser_remaining and job["company"].casefold() in permitted - denied
                    and not record["envelope_present"] and record["state"] in {"discovered", "qualified", "needs_review", "retryable"}
                    and not key.startswith("unsupported:")
                    and reserve_inspection(ledger.path, job["company"], key)):
                browser_remaining -= 1
                try:
                    form = inspect_browser(job["url"], node=args.node)
                except BrowserInspectionError as exc:
                    ledger.hold(ident, str(exc), retryable=True)
                    added.append(ident)
                    continue
            if (form is None and public_remaining and key.startswith("greenhouse:")
                    and not record["envelope_present"] and record["state"] in {"discovered", "qualified", "needs_review", "retryable"}):
                if record["state"] != "retryable" or (datetime.now(timezone.utc) - datetime.fromisoformat(record["updated_at"])).total_seconds() >= 900:
                    public_remaining -= 1
                    try:
                        form = greenhouse_form(key)
                    except (URLError, OSError, ValueError, TypeError, KeyError):
                        ledger.hold(ident, "Greenhouse public form unavailable; retry after 15 minutes", retryable=True)
                        continue
            if form is not None and not record["envelope_present"] and record["state"] in {"discovered", "qualified", "needs_review", "retryable"}:
                try:
                    resume = choose_attachment(job, profile, args.resume, form)
                except (OSError, ValueError):
                    resume = None
                ledger.prepare(ident, job, qualification, form, resume, contact)
                if args.simulate_approved and ledger.view(ident)["decision"] == "policy":
                    ledger.simulate(ident, job["revision_sha256"])
            else:
                reason = ("Unsupported ATS requires manual review at the original posting URL"
                          if not key.startswith("greenhouse:") else
                          "Needs a trusted form inspection and an existing resume selection")
                if record["state"] != "retryable":
                    ledger.hold(ident, reason)
        added.append(ident)
    return added


def parser():
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("--ledger", type=Path, default=Path("data/applications/phase4.sqlite3"))
    cli.add_argument("--discovery", type=Path, default=ROOT_DB)
    cli.add_argument("--profile", type=Path, default=PROFILE)
    sub = cli.add_subparsers(dest="command", required=True)
    for command in ("scan", "worker"):
        item = sub.add_parser(command)
        item.add_argument("--limit", type=int, default=30)
        if command == "worker":
            item.add_argument("--interval", type=int, default=300)
            item.add_argument("--once", action="store_true")
            item.add_argument("--fixture-dir", type=Path)
            item.add_argument("--inspect-greenhouse", action="store_true", help="Opt in to public schema GETs")
            item.add_argument("--public-limit", type=int, default=2)
            item.add_argument("--browser-employer", action="append", default=[], help="Explicitly allow read-only browser inspection for a reviewed employer")
            item.add_argument("--node", default="node")
            item.add_argument("--resume", type=Path)
            item.add_argument("--simulate-approved", action="store_true", help="Run only policy-approved offline simulations")
    inspect = sub.add_parser("inspect-form", help="Inspect a saved posting publicly; sends no candidate data")
    inspect.add_argument("job_id", type=int)
    prepare = sub.add_parser("prepare")
    prepare.add_argument("job_id", type=int)
    source = prepare.add_mutually_exclusive_group(required=True)
    source.add_argument("--fixture", type=Path)
    source.add_argument("--inspect-greenhouse", action="store_true")
    source.add_argument("--cresta-pilot", action="store_true", help="Read-only Cresta form inspection and local preparation")
    source.add_argument("--saved-pilot", action="store_true", help="Refresh the local preview with the last captured official schema")
    source.add_argument("--centralreach-pilot", action="store_true", help="Combine official Greenhouse API and rendered pilot fields locally")
    source.add_argument("--inspect-browser", action="store_true", help="Inspect a permitted public application page read-only")
    prepare.add_argument("--node", default="node")
    prepare.add_argument("--resume", type=Path)
    prepare.add_argument("--ollama-model", help="Optional local model for review-only written answer proposals")
    report = sub.add_parser("readiness", help="Show a value-redacted pilot report")
    report.add_argument("application_id", type=int)
    acknowledge = sub.add_parser("acknowledge-pilot", help="Record local review only, without dispatch authorization")
    acknowledge.add_argument("application_id", type=int)
    acknowledge.add_argument("version")
    queue = sub.add_parser("list")
    queue.add_argument("--state", choices=STATES)
    show = sub.add_parser("show")
    show.add_argument("application_id", type=int)
    show.add_argument("--private", action="store_true", help="Display decrypted answers on this terminal")
    for command in ("approve", "reject", "request-changes", "withdraw", "simulate"):
        sub.add_parser(command).add_argument("application_id", type=int)
    answer = sub.add_parser("verify-answer")
    answer.add_argument("application_id", type=int)
    answer.add_argument("field_id")
    follow = sub.add_parser("follow-up")
    follow.add_argument("application_id", type=int)
    follow.add_argument("status", choices=("none", "planned", "completed"))
    external = sub.add_parser("external", help="Import verified external records or hold for reconciliation")
    external_sub = external.add_subparsers(dest="external_action", required=True)
    external_sub.add_parser("confirm-existing").add_argument("application_id", type=int)
    hold = external_sub.add_parser("hold")
    hold.add_argument("job_id", type=int)
    hold.add_argument("--artifact", type=Path)
    external_sub.add_parser("list")
    interventions = sub.add_parser("interventions", help="Summarize or import verified Work transcript answers")
    interventions.add_argument("application_id", type=int)
    interventions.add_argument("--transcript", type=Path)
    sub.add_parser("preflight").add_argument("application_id", type=int)
    sub.add_parser("health")
    sub.add_parser("dashboard", help="Open the unified JobFit dashboard")
    policy = sub.add_parser("policy")
    policy.add_argument("--import-json", type=Path)
    verified = sub.add_parser("verified-profile")
    verified.add_argument("file", type=Path, help="Use - to read verified information from stdin")
    verified.add_argument("--merge", action="store_true")
    derived = sub.add_parser("derive-approved-resume", help="Create a DOCX from the pinned corrected source")
    derived.add_argument("job_id", type=int)
    derived.add_argument("output", type=Path)
    return cli


def operate(args, ledger):
    command = args.command
    if command in {"scan", "worker"}:
        if args.limit < 1 or (command == "worker" and args.interval < 30):
            raise ValueError("Use a positive limit and a worker interval of at least 30 seconds")
        if command == "worker" and not 1 <= args.public_limit <= 5:
            raise ValueError("Public form request limit must be between 1 and 5 per pass")
        while True:
            ids = ingest(ledger, args, hold=command == "worker")
            print(json.dumps({"mode": "offline", "shortlist_application_ids": ids}), flush=True)
            if command == "scan" or args.once:
                return None
            time.sleep(args.interval)
    if command == "external":
        if args.external_action == "confirm-existing":
            return ledger.import_observed_submission(args.application_id)
        if args.external_action == "list":
            return ledger.external.entries()
        jobs = read_shortlist(args.discovery, args.profile, args.job_id)
        if not jobs:
            raise ValueError("No matching shortlisted posting for reconciliation")
        job, key, qualification = jobs[0]
        if not ledger.external_status(key):
            ident = ledger.adopt(job, key, qualification)
            ledger.external.hold(job, artifact=args.artifact)
            ledger.hold(ident, "External submission claim needs authoritative confirmation")
        else:
            ledger.external.hold(job, artifact=args.artifact)
        return {"status": ledger.external_status(key)["status"]}
    if command == "interventions":
        from .application_interventions import import_rows, reconstruction
        record = ledger.view(args.application_id, private=True)
        if not record.get("prepared"):
            raise ValueError("Prepare a record before matching a transcript to the official form")
        profile = ledger.setting("verified")
        if args.transcript:
            updated, report = import_rows(record["prepared"], load_json(args.transcript), profile)
            if ledger.shared_profile_db and ledger.shared_profile_db != ledger.path.resolve():
                shared = ApplicationLedger(ledger.shared_profile_db)
                # Derive the shared update separately so local-only bindings do not leak across ledgers.
                updated, _ = import_rows(record["prepared"], load_json(args.transcript), shared.setting("verified"))
                shared.configure("verified", updated)
            else:
                ledger.configure("verified", updated)
        else:
            report = reconstruction(record["prepared"], profile)
        ledger.save_intervention_audit(args.application_id, report)
        return report
    if command == "preflight":
        record = ledger.view(args.application_id, private=True)
        snapshot = json.loads(record["snapshot"])
        prepared = record.get("prepared") or {}
        form = prepared.get("form") or {}
        answers = prepared.get("answers", {})
        return {"employer": record["employer"], "title": record["title"],
                "external_status": record.get("external_status"), "live_submission": False,
                "application_version": prepared.get("preview_version"),
                "resume_preapproved": prepared.get("resume_preapproved", False),
                "required_questions_for_review": [field["label"] for field in form.get("fields", [])
                    if field["required"] and not field.get("provider_derived") and field["id"] not in answers],
                "local_readiness": snapshot.get("pilot_readiness"), "blockers": json.loads(record["reasons"])}
    if command == "inspect-form":
        jobs = read_shortlist(args.discovery, args.profile, args.job_id)
        if not jobs or not jobs[0][1].startswith("greenhouse:"):
            raise ValueError("No saved Greenhouse shortlist posting for public inspection")
        return greenhouse_form(jobs[0][1])
    if command == "prepare":
        jobs = read_shortlist(args.discovery, args.profile, args.job_id)
        if not jobs:
            raise ValueError("Posting is missing or no longer shortlisted")
        job, key, qualification = jobs[0]
        ident = ledger.adopt(job, key, qualification)
        if key.startswith("unsupported:"):
            ledger.hold(ident, "Unsupported ATS requires manual review at the original posting URL")
            return ledger.view(ident)
        if args.fixture:
            form = load_json(args.fixture)
            if form.get("origin") != "fixture":
                raise ValueError("Local fixtures must declare fixture origin")
        elif args.saved_pilot:
            existing = ledger.view(ident, private=True)
            prepared = existing.get("prepared", {})
            form = prepared.get("form", {})
            if not form.get("pilot") or prepared.get("revision") != job["revision_sha256"]:
                raise ValueError("No captured pilot for this posting revision; inspect the official form again")
        elif args.inspect_browser or args.centralreach_pilot or args.cresta_pilot:
            if ledger.view(ident)["state"] in {"submitting", "submitted", "rejected", "withdrawn"}:
                raise ValueError("This application cannot be prepared again")
            if job["company"].casefold() in {employer.casefold() for employer in ledger.setting("policy")["blocked_employers"]}:
                ledger.hold(ident, "Employer explicitly blocked by policy")
                return ledger.view(ident)
            if args.cresta_pilot:
                from .application_cresta import CRESTA_KEY
                if key != CRESTA_KEY:
                    raise ValueError("This adapter is for the exact Cresta pilot posting")
            if args.centralreach_pilot:
                from .application_pilot import PILOT_KEY
                if key != PILOT_KEY:
                    raise ValueError("The pilot adapter is only for the exact CentralReach posting")
            if not reserve_inspection(ledger.path, job["company"], key):
                raise ValueError("Employer or posting browser inspection limit reached")
            try:
                form = inspect_browser(job["url"], node=args.node)
                if args.cresta_pilot:
                    from .application_cresta import cresta_form
                    form = cresta_form(greenhouse_form(key), form)
                if args.centralreach_pilot:
                    from .application_pilot import pilot_form
                    form = pilot_form(greenhouse_form(key), form)
            except (BrowserInspectionError, URLError, ValueError) as exc:
                ledger.hold(ident, str(exc), retryable=True)
                return ledger.view(ident)
        else:
            if not key.startswith("greenhouse:"):
                ledger.hold(ident, "No public form inspector for this ATS")
                return ledger.view(ident)
            try:
                form = greenhouse_form(key)
            except (URLError, OSError, ValueError, TypeError, KeyError):
                ledger.hold(ident, "Public form inspection failed; retry preparation", retryable=True)
                return ledger.view(ident)
        try:
            resume = choose_attachment(job, ledger.setting("verified"), args.resume, form)
        except (OSError, ValueError):
            resume = None
        evidence, selector = None, None
        if args.ollama_model:
            from .application_preparation import local_ollama_selector
            from .qualification import load_profile
            selector = local_ollama_selector(args.ollama_model)
            evidence = {item["id"]: item["claim"] for item in load_profile(args.profile)
                        if item["category"] == "professional"}
        ledger.prepare(ident, job, qualification, form, resume, contact_profile(),
                       evidence=evidence, selector=selector)
        return ledger.view(ident)
    if command == "readiness":
        record = ledger.view(args.application_id)
        summary = json.loads(record["snapshot"]).get("pilot_readiness")
        if not summary:
            raise ValueError("No pilot readiness report for this application")
        return {"employer": record["employer"], "title": record["title"], **summary}
    if command == "acknowledge-pilot":
        record = ledger.view(args.application_id)
        jobs = read_shortlist(args.discovery, args.profile, record["discovery_id"])
        if not jobs or jobs[0][0]["revision_sha256"] != json.loads(record["snapshot"]).get("revision"):
            raise ValueError("Saved posting changed; prepare the pilot again")
        ledger.acknowledge_pilot(args.application_id, args.version)
        return {"status": "Local readiness review recorded; no dispatch authorization"}
    if command == "list":
        return ledger.view(state=args.state)
    if command == "show":
        return ledger.view(args.application_id, private=args.private)
    if command == "approve":
        ledger.approve(args.application_id)
    elif command in {"reject", "request-changes"}:
        ledger.review(args.application_id, command)
    elif command == "withdraw":
        ledger.withdraw(args.application_id)
    elif command == "simulate":
        record = ledger.view(args.application_id)
        jobs = read_shortlist(args.discovery, args.profile, record["discovery_id"])
        return ledger.simulate(args.application_id, jobs[0][0]["revision_sha256"] if jobs else None)
    elif command == "policy":
        if args.import_json:
            ledger.configure("policy", load_json(args.import_json))
        return ledger.setting("policy")
    elif command == "verified-profile":
        update = json.load(sys.stdin) if str(args.file) == "-" else load_json(args.file)
        if args.merge:
            current = ledger.setting("verified")
            retired = sorted(set(current.get("retired_resume_hashes", [])) | set(update.get("retired_resume_hashes", [])))
            conditional = {**current.get("conditional_resume_approvals", {}), **update.get("conditional_resume_approvals", {})}
            conditional = {key: value for key, value in conditional.items() if value.get("sha256") not in retired}
            update = {**current, **update, "answers": {**current.get("answers", {}), **update.get("answers", {})},
                      "retired_resume_hashes": retired, "conditional_resume_approvals": conditional}
        ledger.configure("verified", update)
        return {"status": "Imported to per-user encrypted storage"}
    elif command == "derive-approved-resume":
        from .application_resume_standing import write_variant
        selected = read_shortlist(args.discovery, args.profile, args.job_id, limit=1)
        if not selected:
            raise ValueError("Select a shortlisted posting")
        job, key, _ = selected[0]
        if ledger.external_status(key):
            raise ValueError("Posting is protected by the submission registry")
        return {"resume_sha256": write_variant(job, ledger.setting("verified"), args.output),
                "status": "Approved by standing preservation policy for the matching role"}
    elif command == "verify-answer":
        value = getpass("Enter an answer you have personally verified: ")
        ledger.record_verified_answer(args.application_id, args.field_id, value)
        return {"status": "Encrypted answer saved. Prepare the application again."}
    elif command == "follow-up":
        ledger.follow_up(args.application_id, args.status)
    elif command == "health":
        jobs = read_shortlist(args.discovery, args.profile, limit=1)
        ledger.view()
        return {"mode": "offline", "live_submission": False, "ledger": "ok",
                "saved_shortlist_accessible": True, "contains_shortlist": bool(jobs)}
    elif command == "dashboard":
        from .application_dashboard import show_dashboard
        folder = ledger.path.parent
        archives = [*sorted(folder.glob("phase4-demo-*/ledger.sqlite3")),
                    folder / "phase4d-review.sqlite3", folder / "phase4f-cresta.sqlite3"]
        show_dashboard(ledger, archives, discovery=args.discovery)
    return None


def run(argv=None):
    cli = parser()
    args = cli.parse_args(argv)
    try:
        if args.ledger.resolve() in {args.discovery.resolve(), ROOT_DB.resolve()} or (
            args.ledger.exists() and args.discovery.exists() and args.ledger.samefile(args.discovery)
        ):
            raise ValueError("Application ledger must be separate from the discovery database")
        read_only = args.command == "dashboard"
        result = operate(args, ApplicationLedger(args.ledger, read_only=read_only,
            shared_profile_db=Path("data/applications/phase4.sqlite3"),
            external_registry=Path("data/applications/external-submissions.sqlite3")))
        if result is not None:
            print(json.dumps(result, ensure_ascii=False, indent=2))
    except (OSError, ValueError, KeyError, TypeError, sqlite3.Error) as exc:
        # Avoid echoing arbitrary file paths or private field values in ordinary errors.
        if type(exc) is ValueError:
            cli.exit(1, f"Application error: {exc}\n")
        cli.exit(1, f"Application error: {type(exc).__name__}; check local input and database settings.\n")
    except KeyboardInterrupt:
        return 130
    return 0


if __name__ == "__main__":
    raise SystemExit(run())
