"""Build and summarize the CentralReach Greenhouse pilot without transmitting answers."""
from copy import deepcopy
import hashlib
import json

from .application_ats import validate_form


PILOT_KEY = "greenhouse:centralreach:4407401009"
PILOT_NOTES = {
    "first_name": ("Standard text", "Confirm the exact first name to enter; the profile currently stores a full name."),
    "last_name": ("Standard text", "Confirm the exact last name to enter."),
    "preferred_name": ("Optional text", "Leave blank unless you choose to provide a preferred first name."),
    "email": ("Standard text", "Verified contact detail; value is visible only in the private preview."),
    "phone": ("Standard text", "Verified contact detail; confirm the matching country code."),
    "pilot-country": ("Manual country selector", "Confirm the country for the phone control. Citizenship does not determine this answer."),
    "location": ("Manual city autocomplete", "Confirm the current city and state, then select the exact autocomplete match."),
    "latitude": ("Derived by city control", "Select the city in the official form. Do not supply coordinates separately."),
    "longitude": ("Derived by city control", "Select the city in the official form. Do not supply coordinates separately."),
    "resume": ("Manual hosted attachment; local fixture supported", "DOCX is accepted. Approve the exact saved file and its claims before uploading."),
    "question_7600123009": ("Required text", "Provide the exact LinkedIn profile URL."),
    "question_7600124009": ("Optional text", "Leave blank unless you want to provide a website."),
    "question_7600125009": ("Manual custom dropdown", "Confirm your answer to the exact work-authorization and future-sponsorship question."),
    "question_7710594009": ("Manual custom dropdown", "Confirm whether you have worked for Roper Technologies or any subsidiary or affiliate."),
}
CHECKLIST = (
    "Technical: confirm the official page is current and recheck its form fingerprint and required controls.",
    "Candidate: confirm the missing answers, review the privacy notice, and approve the exact resume hash.",
    "Employer: for JobFit dispatch, confirm a permitted automation workflow and obtain any required employer-issued access.",
    "Authorization: separately authorize this exact employer, posting, workflow, form fingerprint, and application version.",
    "Execution: validate authoritative confirmation and reconciliation in an authorized sandbox before enabling live dispatch.",
)


def pilot_form(api_form, browser_form):
    if any(form["posting_key"] != PILOT_KEY or form["origin"] != "public"
           for form in (api_form, browser_form)):
        raise ValueError("Pilot schema must come from both public CentralReach sources")
    form = deepcopy(api_form)
    if not {"email", "location", "question_7600123009", "question_7600125009", "question_7710594009"} <= {
            field["id"] for field in form["fields"]}:
        raise ValueError("CentralReach form changed; review the current page before using this pilot")
    if not any(field["label"].strip(" *:").casefold() == "country" for field in browser_form["fields"]):
        raise ValueError("Country selector could not be confirmed in the rendered page")
    for field in form["fields"]:
        if field["id"] in {"latitude", "longitude"}:
            field["provider_derived"] = True
        elif field["id"] == "location":
            field["key"] = "location"
    form["fields"].append({"id": "pilot-country", "label": "Country", "kind": "text", "key": "phone_country",
                           "required": True, "source_group": "hosted_country_picker"})
    form["fields"].append({"id": "pilot-privacy", "label": "Applicant privacy notice and AI Talent Matching disclosure",
                           "kind": "unsupported", "required": False, "source_group": "hosted_notice"})
    form["pilot"] = True
    form["provenance"] = {
        **browser_form["provenance"],
        "api_source": api_form["provenance"]["source"],
        "api_payload_sha256": api_form["provenance"]["payload_sha256"],
        "browser_sha256": browser_form["provenance"]["payload_sha256"],
    }
    material = {"fields": form["fields"], "browser": form["provenance"]["browser_sha256"]}
    form["provenance"]["payload_sha256"] = hashlib.sha256(
        json.dumps(material, ensure_ascii=False, sort_keys=True).encode()).hexdigest()
    return validate_form(form, PILOT_KEY)


def readiness_summary(form, answers, resume, version, approved, blockers, conditional=None):
    conditional = conditional or {}
    conditional_matches = bool(resume) and conditional.get("sha256") == resume["sha256"]
    rows = []
    for field in form["fields"]:
        ident = field["id"]
        interaction, note = PILOT_NOTES.get(ident, (field["kind"], ""))
        if ident == "pilot-privacy":
            status, interaction = "Review notice", "Human review"
            note = "The public form shows disclosures. No separate required consent checkbox was observed; confirm at time of use."
        elif ident in {"latitude", "longitude"}:
            status = "Manually derived"
        elif ident == "resume" and resume and ident in answers:
            status = ("Approved file selected" if approved else "Conditionally approved; facts unverified"
                      if conditional_matches else "Selected; exact file approval needed")
        elif ident in answers:
            status = "Verified locally"
        elif field["required"]:
            status = "Manual input needed" if field["kind"] == "unsupported" else "Missing verified answer"
        else:
            status = "Optional; omitted"
            if field.get("source_group") in {"compliance", "demographic_questions"}:
                note = "Voluntary or informational; no answer has been inferred."
            elif "cover letter" in field["label"].lower():
                note = "Optional. No cover letter selected."
        rows.append({"id": ident, "label": field["label"], "required": field["required"],
                     "status": status, "interaction": interaction, "note": note})
    return {"rows": rows, "application_version": version,
            "form_fingerprint": form["provenance"]["payload_sha256"],
            "source": form["provenance"]["source"], "observed_at": form["provenance"]["observed_at"],
            "resume_sha256": resume["sha256"] if resume else None, "resume_preapproved": approved,
            "conditional_resume_approval": conditional_matches,
            "resume_facts_to_verify": conditional.get("pending_facts", []) if conditional_matches else [],
            "wording_retention": resume.get("wording_retention") if resume else None,
            "blockers": blockers, "checklist": CHECKLIST}


def explain_readiness(summary):
    lines = [f"Application version: {summary['application_version']}",
             f"Form SHA-256: {summary['form_fingerprint']}",
             f"Resume SHA-256: {summary['resume_sha256'] or 'No resume selected'}",
             f"Exact resume preapproved: {'Yes' if summary['resume_preapproved'] else 'No'}",
             "Live submission: Disabled"]
    if summary.get("conditional_resume_approval"):
        lines += ["Conditional resume approval recorded for this hash.",
                  *(f"• Still to verify: {item}" for item in summary["resume_facts_to_verify"])]
    lines += ["", "Form fields"]
    for row in summary["rows"]:
        required = "Required" if row["required"] else "Optional"
        lines.append(f"• {row['label']} · {required} · {row['status']} · {row['interaction']}")
        if row["status"] == "Verified locally" and row["interaction"].startswith("Manual"):
            lines.append("  Use the verified value from the private preview when completing the hosted control.")
        elif row["note"] and row["status"] != "Verified locally":
            lines.append("  " + row["note"])
    blockers = [("Final resume approval awaits factual verification"
                 if summary.get("conditional_resume_approval") and reason.startswith("Resume version requires approval")
                 else reason) for reason in summary["blockers"]]
    lines += ["", "Automatic submission blockers", *(f"• {reason}" for reason in blockers),
              "", "Before dispatch", *(f"• {step}" for step in summary["checklist"])]
    return "\n".join(lines)
