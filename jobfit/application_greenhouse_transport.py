"""Independent, contract-scoped Greenhouse hosted browser execution."""
from base64 import b64encode
from dataclasses import asdict
from hashlib import sha256
import json
import os
from pathlib import Path
from queue import Empty, Queue
import subprocess
from threading import Thread
from urllib.parse import urlsplit

from .application_agent import encode, prepare_answers
from .application_ats import posting_key
from .application_auto import ReviewRequired
from .application_browser_liveform import browser_url, normalize_browser, observe_browser
from .application_controlled_browser import Preparation
from .application_greenhouse_browser import DOCX, PLAYWRIGHT_ENV
from .application_lever_transport import eligibility_key

SCRIPT = Path(__file__).resolve().parent.parent / "scripts/jobfit-greenhouse-worker.cjs"
WORKFLOW = "greenhouse-hosted-worker"


def schema_hash(raw):
    return sha256(encode(raw).encode()).hexdigest()


def reviewed_form(key, url, raw):
    if raw.get("barrier") or raw.get("multiStep") or raw.get("submitControls") != [
            {"label": "Submit application", "disabled": False}]:
        raise ValueError("This hosted form requires manual navigation or review")
    form = normalize_browser(key, url, raw)
    controls = {item["id"]: item for item in raw["fields"]}
    fields = []
    for field in form["fields"]:
        observed = controls.get(field["id"], {})
        if observed.get("ariaHidden") == "true" and observed.get("tabIndex") == -1:
            continue
        if field["id"] == "resume" and field["kind"] == "file":
            field = {**field, "key": "resume"}  # The Greenhouse attachment label may read 'Attach'.
        if field["id"] in {"country", "candidate-location"}:
            expected = "country" if field["id"] == "country" else "location (city)"
            if observed.get("role") != "combobox" or field["label"].rstrip(" *:").casefold() != expected:
                raise ValueError("Unexpected country or city widget")
            field = {**field, "kind": "text", "key": "phone_country" if expected == "country" else "location"}
        fields.append(field)
    return {**form, "workflow": WORKFLOW, "fields": fields}


class BrowserSession:
    def __init__(self, node):
        env = {key: val for key, val in os.environ.items() if key.upper() in PLAYWRIGHT_ENV}
        self.proc = subprocess.Popen([node, str(SCRIPT)], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                     stderr=subprocess.DEVNULL, env=env, text=True, encoding="utf-8")
        self.events = Queue()

        def read():
            for line in self.proc.stdout:
                self.events.put(line)
            self.events.put(None)

        Thread(target=read, daemon=True).start()

    def send(self, value):
        self.proc.stdin.write(json.dumps(value) + "\n")
        self.proc.stdin.flush()

    def receive(self, kind):
        try:
            line = self.events.get(timeout=80)
            value = json.loads(line) if line is not None else {}
        except (Empty, ValueError) as exc:
            raise ReviewRequired("Hosted browser timed out or returned no trusted evidence") from exc
        if value.get("kind") != kind:
            raise ReviewRequired("Hosted browser paused at " + str(value.get("reason", "unverified response")))
        return value

    def close(self):
        try:
            self.proc.stdin.close()
            self.proc.wait(timeout=4)
        except (OSError, subprocess.TimeoutExpired):
            if self.proc.poll() is None:
                self.proc.kill()
                self.proc.wait(timeout=3)
        finally:
            self.proc.stdout.close()


class GreenhouseHostedTransport:
    def __init__(self, contract, verified_profile, *, node="node"):
        self.contract = contract
        self.verified_profile = verified_profile
        self.node = node
        self.job = None
        self.session = None
        self.witness = None

    def load_eligible_preparation(self, job, qualification):
        if posting_key(job["url"]) != self.contract["posting"] or job["company"] != self.contract["employer"]:
            raise ReviewRequired("The employer permission record does not match the posting")
        self.job = job
        return self.prepare()[0]

    def prepare(self):
        from .application_cli import choose_attachment
        from .application_resume_standing import approval_source
        verified = self.verified_profile()
        job = self.job
        key = self.contract["posting"]
        confirmation = verified.get("posting_confirmations", {}).get(key, {})
        if confirmation.get("revision") != job["revision_sha256"]:
            confirmation = verified.get("verified_workflow_eligibility", {}).get(eligibility_key(job), {})
        if (not confirmation.get("employment_type") or confirmation.get("mandatory_skills_verified") is not True
                or confirmation.get("eligibility_verified") is not True):
            raise ReviewRequired("Mandatory skills, employment terms and eligibility need verification")
        form = self.contract["form"]
        resume = choose_attachment(job, verified, None, form)
        source = approval_source(job, verified, resume) if resume else None
        if not source:
            raise ReviewRequired("No standing-approved DOCX for this role")
        answers, missing, _ = prepare_answers(form, verified, resume, employer=job["company"])
        if missing:
            raise ReviewRequired("Required hosted fields need review: " + "; ".join(missing.values()))
        plan = []
        for field in form["fields"]:
            ident = field["id"]
            if ident not in answers:
                continue
            value = answers[ident]
            kind = field["kind"]
            if ident in {"country", "candidate-location"}:
                picker = self.contract["pickers"].get(ident, {})
                if picker.get("verified_value") != value or not picker.get("exact_option"):
                    raise ReviewRequired(f"Exact autocomplete choice needs verification: {field['label']}")
                value, kind = {"query": value, "option": picker["exact_option"]}, "combo"
            elif kind == "file":
                if ident != "resume" or value != {"attachment_sha256": resume["sha256"]}:
                    raise ReviewRequired("Unsupported attachment requirement")
                value = {"sha256": resume["sha256"], "name": "resume.docx", "mime": DOCX}
            elif kind not in {"text", "choice"}:
                raise ReviewRequired("Unsupported hosted answer or attestation")
            if kind == "choice" and field.get("source_type") == "radio":
                kind = "radio"
            # React-style choices need their own exact picker mapping.
            plan.append({"id": ident, "kind": kind, "value": value,
                         "liveLabel": "" if kind == "file" else field["label"].rstrip(" *:").casefold()})
        if "resume" not in {field["id"] for field in plan}:
            raise ReviewRequired("The hosted form did not expose a supported resume upload")
        answer_hash = sha256(encode(plan).encode()).hexdigest()
        form_hash = self.contract["fingerprint"]
        version = sha256(encode([job["revision_sha256"], form_hash, answer_hash, resume["sha256"],
                                 self.contract["permission_reference"], self.contract["submit_route"],
                                 self.contract["read_origins"]]).encode()).hexdigest()
        return Preparation(key, job["company"], WORKFLOW, form_hash, resume["sha256"], answer_hash, version), plan, resume, source

    def inspect_fingerprint(self):
        key, _, observed = observe_browser(self.job["url"], node=self.node)
        if key != self.contract["posting"] or observed.get("barrier"):
            raise ReviewRequired("Hosted application is unavailable or requires human access")
        return schema_hash(observed)

    def policy_resume_hash(self, preparation):
        current, _, _, source = self.prepare()
        if current != preparation:
            raise ReviewRequired("Prepared resume or verified answers changed")
        return source

    def fill_verified(self, preparation):
        current, fields, resume, _ = self.prepare()
        if current != preparation:
            raise ReviewRequired("Prepared answers or resume changed")
        data = Path(resume["path"]).read_bytes()
        if sha256(data).hexdigest() != preparation.resume_hash:
            raise ReviewRequired("Selected resume changed")
        for field in fields:
            if field["kind"] == "file":
                field["value"]["content"] = b64encode(data).decode()
        self.close()
        self.session = BrowserSession(self.node)
        self.session.send({"url": browser_url(self.job["url"])[1], "fields": fields,
                           "submitRoute": self.contract["submit_route"], "readOrigins": self.contract["read_origins"]})
        self.session.receive("ready")

    def submit_once(self, preparation, attempt):
        if self.session is None:
            raise ValueError("No ready hosted browser session")
        self.session.send({"action": "submit", "attempt": attempt})
        observed = self.session.receive("confirmed")
        self.witness = {**asdict(preparation), "mode": "live", "attempt": attempt,
                        **{key: observed[key] for key in ("confirmation_url", "confirmation_text", "http_status",
                                                         "evidence_reference")}}
        return self.witness.copy()

    def authenticate_receipt(self, evidence):
        return self.witness is not None and evidence == self.witness

    def close(self):
        if self.session is not None:
            session, self.session = self.session, None
            session.close()


def load_hosted_transports(path, verified_profile, *, node="node"):
    path = Path(path)
    entries = json.loads(path.read_text(encoding="utf-8-sig"))
    if not isinstance(entries, list):
        raise ValueError("Hosted Web permission records must be a list")
    result = {}
    for entry in entries:
        if set(entry) != {"posting", "employer", "permission_reference", "observation_file",
                          "pickers", "submit_route", "read_origins"}:
            raise ValueError("Hosted contract missing exact scope or route evidence")
        key = entry["posting"]
        if not isinstance(entry["permission_reference"], str) or not entry["permission_reference"].strip():
            raise ValueError("Verified employer/workflow permission reference is required")
        evidence = json.loads((path.resolve().parent / entry["observation_file"]).read_text(encoding="utf-8-sig"))
        actual, url = browser_url(evidence["official_url"])
        if key != actual or not key.startswith("greenhouse:") or key in result:
            raise ValueError("Hosted contract does not match one unique public Greenhouse job")
        for endpoint in [entry["submit_route"], *entry["read_origins"]]:
            parts = urlsplit(endpoint)
            if parts.scheme != "https" or not parts.hostname or parts.username or parts.password or parts.query or parts.fragment:
                raise ValueError("Unreviewed browser route")
        destination = urlsplit(entry["submit_route"]).hostname
        if not destination or not destination.endswith(".greenhouse.io"):
            raise ValueError("Hosted application destination must be a reviewed Greenhouse endpoint")
        for origin in entry["read_origins"]:
            if urlsplit(origin).path:
                raise ValueError("Read allowlist entries must specify origins only")
        raw = evidence["observation"]
        contract = {**entry, "form": reviewed_form(key, url, raw), "fingerprint": schema_hash(raw)}
        result[key] = GreenhouseHostedTransport(contract, verified_profile, node=node)
    return result
