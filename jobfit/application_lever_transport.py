"""Authorized Lever Postings API transport for reviewed, standard-field forms."""
from hashlib import sha256
from http.client import HTTPSConnection
import json
from pathlib import Path
import re
from urllib.parse import urlencode
from uuid import UUID, uuid4

from .application_agent import encode, prepare_answers
from .application_auto import ReviewRequired
from .application_browser_liveform import normalize_browser, observe_browser
from .application_controlled_browser import Preparation
from .application_private import protect


WORKFLOW = "lever-employer-postings-api"
HOSTS = {"lever": "api.lever.co", "lever-eu": "api.eu.lever.co"}
STANDARD = {"name", "email", "phone", "resume"}
DOCX = "application/vnd.openxmlformats-officedocument.wordprocessingml.document"


def fingerprint(observed):
    return sha256(encode(observed).encode()).hexdigest()


def eligibility_key(job):
    """Reuse verified eligibility only for identical employer, role, location and requirements."""
    return sha256(encode([job["company"], job["title"], job["location"], job["description"]]).encode()).hexdigest()


def api_destination(key):
    match = re.fullmatch(r"(lever|lever-eu):([a-z0-9_-]+):([a-f0-9-]{36})", key)
    if not match:
        raise ValueError("Invalid Lever posting identity")
    provider, board, ident = match.groups()
    if str(UUID(ident)) != ident:
        raise ValueError("Invalid Lever posting ID")
    return HOSTS[provider], f"/v0/postings/{board}/{ident}"


def official_submit(key, secret, content_type, payload):
    host, path = api_destination(key)
    connection = HTTPSConnection(host, timeout=20)
    try:
        connection.request("POST", path + "?" + urlencode({"key": secret}), body=payload,
                           headers={"Content-Type": content_type, "Accept": "application/json"})
        response = connection.getresponse()
        body = response.read(256_001)
        if len(body) > 256_000:
            raise ValueError("Employer response exceeded the receipt limit")
        return response.status, body
    finally:
        connection.close()


def multipart(answers, resume):
    boundary = "jobfit-" + uuid4().hex
    pieces = []
    for key, answer in answers.items():
        pieces.append(f'--{boundary}\r\nContent-Disposition: form-data; name="{key}"\r\n\r\n'.encode()
                      + answer.encode() + b"\r\n")
    pieces.append(f'--{boundary}\r\nContent-Disposition: form-data; name="resume"; filename="resume.docx"\r\n'
                  f'Content-Type: {DOCX}\r\n\r\n'.encode() + resume + b"\r\n")
    pieces.append(f"--{boundary}--\r\n".encode())
    return f"multipart/form-data; boundary={boundary}", b"".join(pieces)


class LeverTransport:
    """A board operator supplies permission, a reviewed schema, and a per-user protected API key."""
    def __init__(self, contract, verified_profile, *, node="node", request=official_submit):
        self.contract = contract
        self.verified_profile = verified_profile
        self.node = node
        self.request = request
        self.url = None
        self.job = None
        self.staged = None
        self.witness = None

    def load_eligible_preparation(self, job, qualification):
        from .application_ats import posting_key
        key = posting_key(job["url"])
        if key != self.contract["posting"] or job["company"] != self.contract["employer"]:
            raise ReviewRequired("Employer permission does not cover this posting")
        self.url, self.job = job["url"], job
        prepared, _, _ = self.prepare(job)
        return prepared

    def prepare(self, job):
        key = self.contract["posting"]
        verified = self.verified_profile()
        approval = verified.get("posting_confirmations", {}).get(key, {})
        if approval.get("revision") != job["revision_sha256"]:
            approval = verified.get("verified_workflow_eligibility", {}).get(eligibility_key(job), {})
        if (not approval.get("employment_type") or approval.get("eligibility_verified") is not True
                or approval.get("mandatory_skills_verified") is not True):
            raise ReviewRequired("This posting's mandatory skills, eligibility or employment terms need review")
        form = self.contract["form"]
        from .application_cli import choose_attachment
        resume = choose_attachment(job, verified, None, form)
        if (not resume or Path(resume["path"]).suffix.lower() != ".docx"
                or resume["sha256"] in verified.get("retired_resume_hashes", [])):
            raise ReviewRequired("No current approved DOCX for this employer and role")
        copied = dict(verified)
        if all(verified.get(field) for field in ("first_name", "last_name")):
            copied["name"] = verified["first_name"] + " " + verified["last_name"]
        answers, missing, _ = prepare_answers(form, copied, resume, employer=job["company"])
        values = {field["key"]: answers[field["id"]] for field in form["fields"]
                  if field.get("key") in STANDARD - {"resume"} and field["id"] in answers}
        if missing or not {"name", "email"} <= set(values):
            raise ReviewRequired("A required Lever answer is missing or unsupported")
        answer_hash = sha256(encode(values).encode()).hexdigest()
        form_hash = self.contract["form_sha256"]
        version = sha256(encode([job["revision_sha256"], form_hash, answer_hash, resume["sha256"],
                                 self.contract["grant_reference"]]).encode()).hexdigest()
        return Preparation(key, job["company"], WORKFLOW, form_hash, resume["sha256"], answer_hash, version), values, resume

    def inspect_fingerprint(self):
        key, _, observed = observe_browser(self.url, node=self.node)
        if key != self.contract["posting"] or observed.get("barrier"):
            raise ReviewRequired("The public Lever form is unavailable or requires a human")
        return fingerprint(observed)

    def policy_resume_hash(self, preparation):
        from .application_resume_standing import approval_source
        current, _, resume = self.prepare(self.job)
        if current != preparation:
            raise ReviewRequired("The approved resume selection changed")
        return approval_source(self.job, self.verified_profile(), resume)

    def fill_verified(self, preparation):
        # This API workflow stages locally; only submit_once transmits data.
        current, answers, resume = self.prepare(self.job)
        if current != preparation:
            raise ReviewRequired("The verified Lever preparation changed")
        data = Path(resume["path"]).read_bytes()
        if sha256(data).hexdigest() != preparation.resume_hash:
            raise ReviewRequired("The selected resume changed")
        self.staged = preparation, multipart(answers, data)

    def submit_once(self, preparation, attempt):
        if not self.staged or self.staged[0] != preparation:
            raise ReviewRequired("No matching staged payload")
        _, (content_type, payload) = self.staged
        self.staged = None
        self.witness = None
        secret = protect(self.contract["credential_file"].read_bytes(), decrypt=True).decode().strip()
        if not secret or len(secret) > 512:
            raise ValueError("Employer's protected Lever credential is unavailable")
        status, raw = self.request(preparation.posting, secret, content_type, payload)
        response = json.loads(raw)
        if status != 200 or response.get("ok") is not True:
            raise ValueError("No authoritative Lever acceptance")
        application_id = str(UUID(response["applicationId"]))
        self.witness = {"mode": "live", "attempt": attempt, "posting": preparation.posting,
                        "version": preparation.version, "form_hash": preparation.form_hash,
                        "resume_hash": preparation.resume_hash, "answer_hash": preparation.answer_hash,
                        "http_status": status, "application_id": application_id,
                        "evidence_reference": sha256(raw).hexdigest()}
        return self.witness.copy()

    def authenticate_receipt(self, evidence):
        return self.witness is not None and self.witness == evidence


class LeverContracts:
    def __init__(self, contracts, verified_profile, node):
        self.contracts = contracts
        self.verified_profile = verified_profile
        self.node = node
        self.adapters = {}

    def __len__(self):
        return len(self.contracts)

    def __contains__(self, key):
        return key in self.contracts or key.rpartition(":")[0] + ":*" in self.contracts

    def __getitem__(self, key):
        if key not in self.adapters:
            contract = self.contracts.get(key) or self.contracts[key.rpartition(":")[0] + ":*"]
            scoped = {**contract, "posting": key, "form": {**contract["form"], "posting_key": key}}
            self.adapters[key] = LeverTransport(scoped, self.verified_profile, node=self.node)
        return self.adapters[key]

    def get(self, key):
        return self[key] if key in self else None


def load_transports(path, verified_profile, *, node="node"):
    entries = json.loads(Path(path).read_text(encoding="utf-8-sig"))
    if not isinstance(entries, list):
        raise ValueError("Lever contracts must be a list")
    result = {}
    for entry in entries:
        if not isinstance(entry, dict) or set(entry) != {"posting", "employer", "grant_reference",
                                                          "credential_file", "observation_file"}:
            raise ValueError("Lever contract requires posting, employer, grant reference and exact schema")
        if not all(isinstance(value, str) and value.strip() for value in entry.values()):
            raise ValueError("Lever contract fields must be nonempty strings")
        key = entry["posting"]
        if key in result:
            raise ValueError("Duplicate Lever posting contract")
        receipt_config = Path(path).resolve().parent
        evidence = json.loads((receipt_config / entry["observation_file"]).read_text(encoding="utf-8-sig"))
        observed = evidence["observation"]
        from .application_browser_liveform import browser_url
        actual, url = browser_url(evidence["official_url"])
        api_destination(actual)
        if (key not in {actual, actual.rpartition(":")[0] + ":*"}
                or observed.get("multiStep") or observed.get("privacyLinks")):
            raise ValueError("Lever form requires manual privacy, step, or identity review")
        form = normalize_browser(actual, url, observed)
        fields = [field for field in form["fields"] if field.get("key") in STANDARD]
        if (any(field["required"] and field not in fields for field in form["fields"])
                or any(field["kind"] == "consent" for field in form["fields"])
                or len(fields) != len({field["key"] for field in fields})
                or not {"name", "email", "resume"} <= {field["key"] for field in fields}):
            raise ValueError("Lever form cannot be filed through the standard-field API adapter")
        credential = receipt_config / entry["credential_file"]
        if not credential.is_file():
            raise ValueError("Employer-issued, DPAPI-protected Lever credential is missing")
        contract = {**entry, "credential_file": credential,
                    "form": {**form, "fields": fields}, "form_sha256": fingerprint(observed)}
        result[key] = contract
    return LeverContracts(result, verified_profile, node)
