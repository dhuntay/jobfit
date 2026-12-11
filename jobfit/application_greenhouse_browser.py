"""Controlled Greenhouse Playwright transport for the inspected Cresta posting."""
from base64 import b64decode, b64encode
from hashlib import sha256
import json
import os
from pathlib import Path
import re
import subprocess
from zipfile import ZipFile
from xml.etree import ElementTree

from .application_agent import attachment, prepare_answers
from .application_ats import greenhouse_form
from .application_browser_liveform import browser_url, inspect_browser
from .application_controlled_browser import Mode, run_browser_write
from .application_cresta import CRESTA_KEY, cresta_form
from .application_cresta_run import prepared_binding
from .application_pilot_fixture import synthetic_config


SCRIPT = Path(__file__).resolve().parent.parent / "scripts/jobfit-greenhouse-fill.cjs"
LIVE_LABELS = {
    "first_name": ("First Name", "text"), "last_name": ("Last Name", "text"),
    "email": ("Email", "text"), "phone": ("Phone", "text"),
    "pilot-country": ("Country", "combo"), "location": ("Location (City)", "combo"),
    "resume": ("Resume/CV", "file"),
}
CONTROLS = {"pilot-country": "country", "location": "candidate-location"}
SYNTHETIC = {
    "first_name": "Test", "last_name": "Candidate", "email": "candidate@example.invalid",
    "phone": "2025550100", "LinkedIn Profile": "https://example.invalid/profile",
    "country": {"query": "United", "option": "United States +1"},
    "candidate-location": {"query": "Test City", "option": "Test City, Region B"},
}
DOCX = "application/vnd.openxmlformats-officedocument.wordprocessingml.document"
PLAYWRIGHT_ENV = {"PATH", "SYSTEMROOT", "WINDIR", "TEMP", "TMP", "USERPROFILE", "LOCALAPPDATA", "APPDATA",
                  "PROGRAMFILES", "PROGRAMFILES(X86)", "PLAYWRIGHT_BROWSERS_PATH",
                  "JOBFIT_PLAYWRIGHT_MODULE", "JOBFIT_BROWSER_EXECUTABLE"}
HOSTED_PERMISSION_CONFIRMED = False


def planned_fields(draft, *, synthetic=False):
    """Use only answers bound by the prepared envelope, and map reviewed widgets exactly."""
    fields = []
    for field in draft["form"]["fields"]:
        ident = field["id"]
        if field.get("provider_derived"):
            continue
        value = draft["answers"].get(ident)
        mapping = LIVE_LABELS.get(ident)
        if field["label"].casefold() == "linkedin profile" and field["kind"] == "text":
            mapping = ("LinkedIn Profile", "text")
        if not mapping:
            if field["required"] or (value is not None and not synthetic):
                raise ValueError("A required or prepared hosted control needs human review")
            continue
        if value is None and not (synthetic and mapping[0] == "LinkedIn Profile"):
            if field["required"] or ident == "resume":
                raise ValueError("A required field or selected resume is unavailable")
            continue
        label, kind = mapping
        dom_id = CONTROLS.get(ident, ident)
        item = {"id": dom_id, "label": label, "kind": kind}
        if kind == "file":
            selected = draft["resume"]
            if not selected or value != {"attachment_sha256": selected["sha256"]}:
                raise ValueError("Resume answer does not match the selected file")
            if synthetic:
                content = synthetic_config(draft["form"], draft["preview_version"])["synthetic_docx"]
                payload = b64encode(content).decode() if isinstance(content, bytes) else content
                item["value"] = {"content": payload, "sha256": sha256(b64decode(payload)).hexdigest(),
                                 "name": "synthetic-pilot.docx", "mime": DOCX}
            else:
                path = Path(selected["path"])
                if path.suffix.lower() != ".docx":
                    raise ValueError("The Cresta upload adapter currently supports only DOCX")
                data = path.read_bytes()
                if sha256(data).hexdigest() != selected["sha256"]:
                    raise ValueError("Selected resume changed; reprepare and authorize again")
                item["value"] = {"content": b64encode(data).decode(), "sha256": selected["sha256"],
                                 "name": "resume.docx", "mime": DOCX}
        elif synthetic:
            item["value"] = SYNTHETIC[dom_id] if dom_id in SYNTHETIC else SYNTHETIC[label]
        elif kind == "combo":
            if ident == "pilot-country":
                if value.casefold() not in {"united states", "united states (+1)", "united states +1"}:
                    raise ValueError("Phone country label requires manual verification")
                item["value"] = {"query": "United States", "option": "United States +1"}
            else:
                item["value"] = {"query": value, "option": value}
        else:
            item["value"] = value
            if not synthetic:
                item["liveLabel"] = label.lower()
        if synthetic and kind == "combo":
            item["options"] = [item["value"]["option"], "Test City, Region A"]
        fields.append(item)
    order = {"country": 0, "candidate-location": 1, "resume": 3}
    return sorted(fields, key=lambda item: order.get(item["id"], 2))


def validate_preparation(record, verified):
    """Check the exact private preview locally. Return field IDs, never values."""
    binding = prepared_binding(record)
    draft = record["prepared"]
    selected = draft.get("resume")
    if (not selected or attachment(selected["path"])["sha256"] != selected["sha256"]
            or selected.get("wording_retention", 0) < 0.90):
        raise ValueError("Selected resume changed; reprepare and authorize again")
    if binding.resume_hash in verified.get("retired_resume_hashes", []):
        raise ValueError("Selected resume was retired; reprepare and authorize again")
    fresh, missing, _ = prepare_answers(draft["form"], verified, selected, employer=record["employer"])
    if missing or fresh != draft["answers"]:
        raise ValueError("Required or verified answers changed; prepare the exact version again")
    return binding, sorted(fresh)


def run_playwright(payload, *, node="node", runner=subprocess.run):
    env = {key: value for key, value in os.environ.items() if key.upper() in PLAYWRIGHT_ENV}
    try:
        result = runner([node, str(SCRIPT)], input=json.dumps(payload), env=env, encoding="utf-8",
                        capture_output=True, timeout=75, check=False)
        report = json.loads(result.stdout)
    except (OSError, subprocess.TimeoutExpired, ValueError) as exc:
        raise ValueError("Browser unavailable; review the application manually") from exc
    if result.returncode or report.get("validated") is not True:
        field = report.get("field")
        location = f" ({field})" if field and re.fullmatch(r"[\w-]{1,100}", field) else ""
        raise ValueError("Browser workflow requires human review: " + report.get("reason", "UNKNOWN") + location)
    return report


def rehearse(record, verified, *, node="node"):
    binding, verified_fields = validate_preparation(record, verified)
    fields = planned_fields(record["prepared"], synthetic=True)
    coverage = [
        {"id": "screening-select", "label": "Team", "kind": "choice", "value": "platform"},
        {"id": "screening-conditional", "label": "Conditional screening answer", "kind": "text",
         "value": "Synthetic verified answer", "conditional": True},
        {"id": "screening-radio", "label": "Screening yes or no", "kind": "radio", "value": "no"},
        {"id": "fixture-privacy", "label": "Synthetic privacy acknowledgement", "kind": "checkbox", "value": True},
        {"id": "step-confirmation", "label": "Confirm synthetic answer", "kind": "text", "value": "Fixture only"},
    ]
    report = run_playwright({"stage": "LOCAL_REHEARSAL", "steps": [fields, coverage]}, node=node)
    return {**report, "version": binding.version, "resume_sha256": binding.resume_hash,
            "verified_fields": verified_fields, "private_values_entered": False}


class GreenhouseBrowserAdapter:
    """Applicant-facing transport; dispatch remains owned by the Phase 4F journal."""
    def __init__(self, record, *, node="node", allow_city_handoff=False):
        self.record = record
        self.node = node
        self.allow_city_handoff = allow_city_handoff

    def inspect_fingerprint(self):
        public = inspect_browser(self.record["url"], node=self.node)
        return cresta_form(greenhouse_form(CRESTA_KEY), public)["provenance"]["payload_sha256"]

    def fill_verified(self, binding):
        key, url = browser_url(self.record["url"])
        if key != binding.posting or key != CRESTA_KEY:
            raise ValueError("Hosted location does not match the authorized posting")
        fields = planned_fields(self.record["prepared"])
        # The city query and any network-backed attachment behavior need employer-
        # permitted transport verification. Keep the fixture-only envelope private.
        if not self.allow_city_handoff:
            raise ValueError("Cresta's required city lookup needs human-assisted completion")
        return run_playwright({"stage": "AUTHORIZED_FILL", "url": url,
                               "steps": [[field for field in fields if field["id"] != "candidate-location"]],
                               "handoff": ["candidate-location"]}, node=self.node)


def authorized_fill(record, verified, *, permission, allowlist, external, node="node", allow_city_handoff=False):
    binding, _ = validate_preparation(record, verified)
    if not external or not resume_is_approved(record, verified):
        raise ValueError("Exact posting resume approval and duplicate registry are required")
    from .application_controlled_browser import validate_mode
    validate_mode(Mode.AUTHORIZED_BROWSER, binding, permission=permission, allowlist=allowlist, external=external)
    if not HOSTED_PERMISSION_CONFIRMED:
        raise ValueError("Cresta hosted automation permission is unverified; use human-assisted review")
    return run_browser_write(Mode.AUTHORIZED_BROWSER, binding, permission=permission,
                             allowlist=allowlist, external=external,
                             adapter=GreenhouseBrowserAdapter(record, node=node,
                                                              allow_city_handoff=allow_city_handoff))


def resume_is_approved(record, verified):
    from .application_resume_standing import standing_approval
    resume = record["prepared"]["resume"]
    if not resume:
        return False
    job = {"title": record.get("title", ""), "company": record["employer"]}
    return (standing_approval(job, verified, resume)
            or verified.get("browser_resume_approvals", {}).get(record["posting_key"]) == resume["sha256"])


def resume_audit(path):
    with ZipFile(path) as doc:
        root = ElementTree.fromstring(doc.read("word/document.xml"))
    namespace = {"w": "http://schemas.openxmlformats.org/wordprocessingml/2006/main"}
    paragraphs = ["".join(p.itertext()) for p in root.findall(".//w:p", namespace)]
    text = " ".join(paragraphs).casefold()
    return {"paragraph_count": len(paragraphs), "has_text": bool(text.strip())}
