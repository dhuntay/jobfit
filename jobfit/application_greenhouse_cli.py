"""Read-only compatibility, local rehearsal, and authorization review for the Cresta pilot."""
import argparse
import json
from pathlib import Path
import sqlite3
import sys

from .application_agent import ApplicationLedger
from .application_ats import greenhouse_form
from .application_browser_liveform import normalize_browser, observe_browser
from .application_cresta import cresta_form
from .application_cresta_run import EXTERNAL, LEDGER
from .application_controlled_browser import Mode, Permission
from .application_external import ExternalRegistry
from .application_greenhouse_browser import (
    HOSTED_PERMISSION_CONFIRMED, authorized_fill, rehearse, resume_audit, resume_is_approved, validate_preparation,
)
from .application_launch_gate import LIVE_KILL_SWITCH


REPORT_NAME = "phase4h-cresta-compatibility.json"
DIRECT_FIELDS = {"first_name", "last_name", "email", "phone"}


def compatibility(raw):
    report = []
    for field in raw["fields"]:
        ident, label, kind = field["id"], field["label"], field["type"]
        folded = label.casefold()
        if field.get("ariaHidden") == "true" and field.get("tabIndex") == -1:
            status = "Widget helper; ignored by the adapter"
        elif ident in DIRECT_FIELDS and kind in {"text", "email", "tel"}:
            status = "Text locator verified read-only; filled and checked locally"
        elif ident == "country" and field.get("role") == "combobox":
            status = "Combobox identified; exact option selection tested locally"
        elif ident == "candidate-location" and field.get("role") == "combobox":
            status = "Human-assisted on employer page; city service/option contract unverified"
        elif ident == "resume" and kind == "file":
            status = "DOCX input identified and staged locally; hosted upload untested"
        elif folded == "linkedin profile" and kind == "text":
            status = "Posting-specific verified answer; text locator tested locally"
        elif any(word in folded for word in ("privacy", "consent", "acknowledg")):
            status = "Privacy or consent requires separate review"
        elif field["required"]:
            status = "Unsupported required control; stop for manual review"
        else:
            status = "Optional and outside this prepared application"
        report.append({"id": ident, "label": label, "required": field["required"], "status": status})
    return report


def inspect_compatibility(record, *, node="node"):
    key, url, raw = observe_browser(record["url"], node=node)
    browser = normalize_browser(key, url, raw)
    form = cresta_form(greenhouse_form(key), browser)
    return {"posting": key, "url": url, "form_sha256": form["provenance"]["payload_sha256"],
            "observed_at": browser["provenance"]["observed_at"], "checks": compatibility(raw),
            "multiple_steps_observed": bool(raw.get("multiStep")),
            "submit_controls": raw.get("submitControls", []),
            "privacy_links": raw.get("privacyLinks", []),
            "consent_control_observed": any(
                any(term in field["label"].casefold() for term in ("privacy", "consent", "acknowledg"))
                for field in raw["fields"]),
            "third_party_upload_and_autofill": "Human-assisted; local DOCX staging supported"}


def dashboard_compatibility(path, posting, observed_hash):
    try:
        report = json.loads(path.read_text(encoding="utf-8-sig"))
        if report["posting"] != posting or report["form_sha256"] != observed_hash:
            return ["Cresta compatibility report needs a fresh matching form inspection."]
        return [
            "Public field compatibility",
            *(f"• {item['label']} — {item['status']}" for item in report["checks"]),
            "Consent: " + ("manual review" if report["consent_control_observed"] else "no consent control observed"),
            "Later steps: " + ("manual review" if report["multiple_steps_observed"] else "none observed"),
            "Final control observed: " + (", ".join(item["label"] for item in report.get("submit_controls", []))
                                          or "none verified by the read-only probe"),
            report["third_party_upload_and_autofill"],
        ]
    except (OSError, ValueError, TypeError, KeyError):
        return ["No Phase 4H compatibility observation saved."]


def main(argv=None):
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("stage", choices=("READ_ONLY", "LOCAL_REHEARSAL", "REVIEW", "AUTHORIZED_FILL", "AUTHORIZED_SUBMIT"))
    cli.add_argument("--node", default="node")
    cli.add_argument("--ledger", type=Path, default=LEDGER)
    cli.add_argument("--shared-profile-db", type=Path, default=Path("data/applications/phase4.sqlite3"))
    cli.add_argument("--application-id", type=int, default=1)
    cli.add_argument("--save-inspection", action="store_true")
    cli.add_argument("--permitted-hosted-workflow", action="store_true",
                     help="Operator has verified the employer permits this exact browser workflow")
    args = cli.parse_args(argv)
    try:
        if args.stage == "AUTHORIZED_SUBMIT":
            if LIVE_KILL_SWITCH:
                raise ValueError("Hosted final submission is disabled by the global kill switch")
            raise ValueError("No verified Greenhouse submission and receipt transport is installed")
        if args.stage == "AUTHORIZED_FILL" and (not args.permitted_hosted_workflow or not sys.stdin.isatty()):
            raise ValueError("Hosted fill needs verified employer permission and an interactive candidate")
        if args.stage == "AUTHORIZED_FILL" and not HOSTED_PERMISSION_CONFIRMED:
            raise ValueError("Cresta hosted automation permission is unverified; use human-assisted review")
        ledger = ApplicationLedger(args.ledger, read_only=True, shared_profile_db=args.shared_profile_db,
                                   external_registry=EXTERNAL)
        if args.stage == "AUTHORIZED_FILL":
            public = ledger.view(args.application_id)
            if ledger.external_status(public["posting_key"]):
                raise ValueError("An external application or reconciliation hold protects this posting")
            excluded = {employer.casefold() for employer in ledger.setting("policy")["blocked_employers"]}
            if public["employer"].casefold() in excluded:
                raise ValueError("This employer is blocked by application policy")
        record = ledger.view(args.application_id, private=args.stage != "READ_ONLY")
        if args.stage == "READ_ONLY":
            value = inspect_compatibility(record, node=args.node)
            if args.save_inspection:
                path = args.ledger.parent / REPORT_NAME
                temporary = path.with_suffix(".tmp")
                temporary.write_text(json.dumps(value, indent=2), encoding="utf-8")
                temporary.replace(path)
        else:
            verified = ledger.setting("verified")
            if args.stage == "LOCAL_REHEARSAL":
                value = rehearse(record, verified, node=args.node)
            elif args.stage == "AUTHORIZED_FILL":
                binding, _ = validate_preparation(record, verified)
                registry = ExternalRegistry(EXTERNAL)
                if registry.lookup(binding.posting):
                    raise ValueError("An external application or reconciliation hold protects this posting")
                print(f"Posting {binding.posting}\nForm {binding.form_hash}\n"
                      f"Resume {binding.resume_hash}\nAnswers {binding.answer_hash}")
                print("This restricted preview may enter verified contact and LinkedIn information and select "
                      "the exact DOCX in the hosted form. The city needs manual completion. Submission is disabled.")
                if not resume_is_approved(record, verified):
                    if input("To approve this resume, type its full SHA-256: ").strip() != binding.resume_hash:
                        raise ValueError("Resume approval was not granted")
                    verified = {**verified, "browser_resume_approvals": {binding.posting: binding.resume_hash}}
                if input("To authorize hosted fill for this preview, type its full version: ").strip() != binding.version:
                    raise ValueError("Exact hosted-fill authorization was not granted")
                # These confirmations apply only to this invocation and never grant dispatch permission.
                value = authorized_fill(record, verified, permission=Permission(binding, Mode.AUTHORIZED_BROWSER),
                    allowlist={(binding.employer, binding.workflow)}, external=registry, node=args.node,
                    allow_city_handoff=True)
            else:
                binding, fields = validate_preparation(record, verified)
                selected = record["prepared"]["resume"]
                cka = verified.get("credentials", {}).get("cka", {})
                value = {"posting": binding.posting, "version": binding.version,
                         "form_sha256": binding.form_hash, "resume": selected["filename"],
                         "resume_sha256": binding.resume_hash, "answer_sha256": binding.answer_hash,
                         "verified_fields": fields, "resume_audit": resume_audit(selected["path"]),
                         "cka_expired_july_2026_in_profile": cka.get("expired_month") in {"2026-07", "July 2026"}
                             and cka.get("status") == "expired",
                         "posting_resume_approved": resume_is_approved(record, verified),
                         "hosted_automation_permitted": HOSTED_PERMISSION_CONFIRMED,
                         "manual_steps": [
                             "Review the exact resume and answers privately before opening the official form.",
                             "Select the matching country and city, attach the approved resume, and verify the filename.",
                             "Review any unexpected required questions and accept any applicable disclosure yourself.",
                             "If you decide to submit later, verify the genuine employer receipt before recording success.",
                         ],
                         "authorization_request": [
                             "Review exact resume, prepared answers, privacy requirements and form fingerprint.",
                             "Confirm employer permission and check the selected resume's approval status.",
                             "Authorize an exact application version for partial browser fill with a city handoff.",
                             "Any eventual final submission requires its own attempt-specific authorization.",
                         ]}
        print(json.dumps(value, indent=2, ensure_ascii=True))
    except (ValueError, OSError, KeyError, sqlite3.Error) as exc:
        cli.exit(1, f"Greenhouse pilot: {exc}\n")


if __name__ == "__main__":
    main()
