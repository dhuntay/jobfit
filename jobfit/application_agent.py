"""Persistent, dry-run-first orchestration for saved JobFit discoveries."""
from __future__ import annotations

from contextlib import contextmanager, closing
from datetime import datetime, timedelta, timezone
import hashlib
import json
from pathlib import Path
import sqlite3
from uuid import uuid4
from zipfile import ZipFile, BadZipFile

from .employer_exclusions import employer_excluded, require_allowed_employer
from .application_experience import experience_summary
from .application_verified_answers import sensitive_question, verified_screening_answer
from .application_external import ExternalRegistry
from .application_ats import posting_key, validate_form
from .application_private import protect
from .application_preparation import propose_written_answers
from .application_submission import FixtureTransport
from .qualification import index_profile_evidence, load_profile, rank_job


TRANSITIONS = {
    "discovered": {"discovered", "qualified", "preparing", "withdrawn"},
    "qualified": {"preparing", "withdrawn"},
    "preparing": {"needs_review", "ready", "retryable"},
    "needs_review": {"approved", "preparing", "rejected", "withdrawn"},
    "ready": {"approved", "preparing", "rejected", "withdrawn"},
    "approved": {"submitting", "preparing", "failed", "needs_review", "rejected", "withdrawn"},
    "submitting": {"submitted", "failed"},
    "retryable": {"preparing", "withdrawn"},
    "failed": {"preparing", "withdrawn"},
    "rejected": set(), "submitted": set(), "withdrawn": set(),
}
STATES = tuple(TRANSITIONS)
DEFAULT_POLICY = {
    "simulation_auto": False, "scope": [], "blocked_employers": [],
    "min_discovery_score": 80, "min_evidence_points": 1, "max_simulations_per_day": 5,
}


def now():
    return datetime.now(timezone.utc).isoformat()


def encode(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True)


def digest(value):
    return hashlib.sha256(value).hexdigest()


def read_shortlist(path, profile, job_id=None, limit=30):
    uri = Path(path).resolve().as_uri() + "?mode=ro"
    with closing(sqlite3.connect(uri, uri=True)) as db:
        db.row_factory = sqlite3.Row
        rows = db.execute("""SELECT * FROM discoveries WHERE status='shortlist'
            AND (? IS NULL OR id=?)""", (job_id, job_id)).fetchall()
    index = index_profile_evidence(load_profile(profile))
    jobs = []
    for row in rows:
        job = dict(row)
        if employer_excluded(job["company"]):
            continue
        try:
            key = posting_key(job["url"])
        except ValueError:
            if job_id is not None:
                raise
            continue
        jobs.append((job, key, rank_job(job, index)))

    def priority(item):
        job, _, qualification = item
        date = job["posted"] or job["first_seen_utc"]
        try:
            parsed = datetime.fromisoformat(date.replace("Z", "+00:00"))
            if parsed.tzinfo is None:
                parsed = parsed.replace(tzinfo=timezone.utc)
            day = parsed.astimezone(timezone.utc).date().toordinal()
        except ValueError:
            day = 0
        return day, qualification["evidence_priority_points"], job["score"], job["id"]

    return sorted(jobs, key=priority, reverse=True)[:limit]


def validate_policy(policy):
    if set(policy) != set(DEFAULT_POLICY) or type(policy["simulation_auto"]) is not bool:
        raise ValueError("Policy must use the documented keys and Boolean simulation_auto")
    for key in ("min_discovery_score", "min_evidence_points", "max_simulations_per_day"):
        if type(policy[key]) is not int or policy[key] < 0:
            raise ValueError(f"Invalid {key}")
    for key in ("scope", "blocked_employers"):
        if not isinstance(policy[key], list):
            raise ValueError(f"{key} must be a list")
    for scope in policy["scope"]:
        if set(scope) != {"employer", "role", "location", "workflow", "employment_type"} or not all(
            isinstance(value, str) and value.strip() and "*" not in value for value in scope.values()
        ):
            raise ValueError("Scope requires exact employer, role, location, workflow and employment type")
    if any(not isinstance(value, str) or not value.strip() for value in policy["blocked_employers"]):
        raise ValueError("Invalid blocked employer")
    if policy["simulation_auto"] and not policy["scope"]:
        raise ValueError("Automatic simulation requires explicit scope")
    if policy["max_simulations_per_day"] < 1:
        raise ValueError("At least one daily simulation must be allowed")
    return policy


def attachment(path):
    path = Path(path).resolve(strict=True)
    if path.suffix.lower() not in {".docx", ".pdf"} or not path.is_file():
        raise ValueError("Select an existing DOCX or PDF resume")
    if not 0 < path.stat().st_size <= 10_000_000:
        raise ValueError("Resume must be nonempty and no larger than 10 MB")
    data = path.read_bytes()
    signature = b"%PDF-" if path.suffix.lower() == ".pdf" else b"PK\x03\x04"
    if not data.startswith(signature):
        raise ValueError("Resume extension does not match its file signature")
    if path.suffix.lower() == ".docx":
        try:
            with ZipFile(path) as docx:
                if not {"[Content_Types].xml", "word/document.xml"} <= set(docx.namelist()):
                    raise ValueError("Resume is not a Word document")
        except BadZipFile as exc:
            raise ValueError("Resume is not a readable DOCX") from exc
    return {"path": str(path), "filename": path.name, "sha256": digest(data), "validation": "file_validated"}


def select_resume(job, verified, explicit_path=None):
    if explicit_path is not None:
        return attachment(explicit_path)
    from .application_resume_standing import sources, standing_approval
    entries = sorted(verified.get("resume_catalog", []),
                     key=lambda entry: (Path(entry["path"]).suffix.lower() != ".docx",
                                        entry.get("employer") != job["company"]))
    for entry in entries:
        if entry["role"] != job["title"] or entry.get("employer") not in {None, job["company"]}:
            continue
        try:
            resume = attachment(entry["path"])
        except (OSError, ValueError):
            continue
        if resume["sha256"] != entry["sha256"] or resume["sha256"] in verified.get("retired_resume_hashes", []):
            continue
        if (standing_approval(job, verified, resume) if verified.get("standing_resume_sources")
                else resume["sha256"] in verified.get("approved_resume_hashes", [])):
            return resume
    for source in sources(job, verified):
        if standing_approval(job, verified, source):
            return source
    return None


def answer_binding(form, field):
    identity = [form["posting_key"], form["workflow"], field["id"], field["label"]]
    if form["origin"] == "public":
        identity.append(digest(encode(field).encode()))
    return encode(identity)


def prepare_answers(form, verified, resume, *, employer=None):
    answers, missing, rationale = {}, {}, {}
    for field in form["fields"]:
        ident, kind = field["id"], field["kind"]
        if field.get("provider_derived"):
            continue
        condition = field.get("visible_if")
        if condition and answers.get(condition["field"]) != condition["value"]:
            if condition["field"] not in answers and field["required"]:
                missing[ident] = f"Conditional field needs review: {field['label']}"
            continue
        key = field.get("key")
        verified_keys = {"name", "first_name", "last_name", "email", "phone", "us_citizen",
                         "work_authorization", "location", "employment_history", "phone_country",
                         "phone_country_code", "city", "state", "zip"}
        value = verified.get(key) if key in verified_keys else None
        if field.get("origin", "standard") != "standard":
            value = None
        screening_key = None
        if kind in {"text", "choice", "consent"}:
            binding = answer_binding(form, field)
            if sensitive_question(field):
                screening_key, value = verified_screening_answer(field, verified, employer=employer)
            elif value is None:
                value = verified.get("answers", {}).get(binding)
            if (value is None and not sensitive_question(field)
                    and field.get("source_group") not in {"compliance", "data_compliance"}):
                screening_key, value = verified_screening_answer(field, verified, employer=employer)
            valid = isinstance(value, str) and bool(value.strip())
            if kind == "consent":
                valid = value == "Yes" and key is None
            if kind == "choice":
                valid = valid and value in field.get("choices", [])
        else:
            valid = kind == "file" and key == "resume" and resume is not None
            if valid and field.get("accept"):
                suffix = Path(resume["path"]).suffix.lower()
                mime = {".docx": "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
                        ".pdf": "application/pdf"}.get(suffix)
                accepted = {part.strip().lower() for part in field["accept"].split(",")}
                valid = suffix in accepted or (mime is not None and mime in accepted)
            value = {"attachment_sha256": resume["sha256"]} if valid else None
        if valid:
            answers[ident] = value
            rationale[ident] = "Selected resume hash" if kind == "file" else (
                f"Verified profile field: {screening_key or key}" if screening_key or key and key in verified
                else "Exact verified question binding")
        elif field["required"]:
            missing[ident] = f"Required field needs a verified answer: {field['label']}"
    return answers, missing, rationale


class ApplicationLedger:
    def __init__(self, path, crypt=protect, *, read_only=False, shared_profile_db=None, external_registry=None):
        self.path = Path(path)
        self.crypt = crypt
        self.external = ExternalRegistry(external_registry) if external_registry else None
        self.shared_profile_db = Path(shared_profile_db).resolve() if shared_profile_db else None
        self.read_only = read_only
        if read_only:
            return
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self.transaction() as db:
            version = db.execute("PRAGMA user_version").fetchone()[0]
            if version > 2:
                raise ValueError("Application ledger was created by a newer version")
            if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='discoveries'").fetchone():
                raise ValueError("Application ledger cannot use the discovery database")
            schema = """
            CREATE TABLE IF NOT EXISTS application_records (
                id INTEGER PRIMARY KEY, posting_key TEXT NOT NULL UNIQUE, discovery_id INTEGER NOT NULL,
                employer TEXT NOT NULL, title TEXT NOT NULL, location TEXT NOT NULL, url TEXT NOT NULL,
                state TEXT NOT NULL, snapshot TEXT NOT NULL, reasons TEXT NOT NULL DEFAULT '[]',
                blocked INTEGER NOT NULL DEFAULT 0, envelope BLOB, decision TEXT, attempt TEXT,
                receipt TEXT, submitted_at TEXT, updated_at TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS application_events (
                id INTEGER PRIMARY KEY, application_id INTEGER NOT NULL REFERENCES application_records(id),
                state TEXT NOT NULL, at TEXT NOT NULL, note TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS application_settings (
                name TEXT PRIMARY KEY, value BLOB NOT NULL
            );
            """
            for statement in schema.split(";"):
                if statement.strip():
                    db.execute(statement)
            if version < 2:
                db.execute("ALTER TABLE application_records ADD COLUMN follow_up TEXT NOT NULL DEFAULT 'none'")
            db.execute("PRAGMA user_version=2")

    @contextmanager
    def transaction(self):
        target = self.path.resolve().as_uri() + "?mode=ro" if self.read_only else self.path
        with closing(sqlite3.connect(target, uri=self.read_only, timeout=15)) as db, db:
            db.row_factory = sqlite3.Row
            db.execute("PRAGMA foreign_keys=ON")
            db.execute("BEGIN" if self.read_only else "BEGIN IMMEDIATE")
            yield db

    def _transition(self, db, ident, state, note, **values):
        if state not in TRANSITIONS[self._row(db, ident)["state"]]:
            raise ValueError(f"Illegal application transition to {state}")
        updated = {"state": state, "updated_at": now(), **values}
        clause = ", ".join(f"{column}=?" for column in updated)
        db.execute(f"UPDATE application_records SET {clause} WHERE id=?", (*updated.values(), ident))
        db.execute("INSERT INTO application_events(application_id,state,at,note) VALUES(?,?,?,?)",
                   (ident, state, updated["updated_at"], note))

    def external_status(self, key):
        return self.external.lookup(key) if self.external else None

    def _require_no_external(self, key):
        if self.external_status(key):
            raise ValueError("Posting has an external submission or reconciliation hold")

    def import_observed_submission(self, ident):
        if self.external is None:
            raise ValueError("External submission registry is unavailable")
        record = self.view(ident)
        evidence = self.external.confirm_observed(record)
        with self.transaction() as db:
            current = self._row(db, ident)
            receipt = json.loads(current["receipt"])
            if receipt.get("submission_source") != "ChatGPT Work":
                receipt.update(submission_source="ChatGPT Work", application_status="EXTERNALLY_SUBMITTED")
                db.execute("UPDATE application_records SET receipt=? WHERE id=?", (encode(receipt), ident))
                db.execute("INSERT INTO application_events(application_id,state,at,note) VALUES(?,?,?,?)",
                           (ident, "submitted", now(), "Imported verified external confirmation from ChatGPT Work"))
        self.external.register_source(record["posting_key"], self.path)
        return evidence

    def adopt(self, job, key, qualification):
        require_allowed_employer(job["company"])
        self._require_no_external(key)
        snapshot = {**qualification, "revision": job["revision_sha256"]}
        with self.transaction() as db:
            row = db.execute("SELECT id FROM application_records WHERE posting_key=?", (key,)).fetchone()
            if row:
                return row["id"]
            ident = db.execute("""INSERT INTO application_records
                (posting_key,discovery_id,employer,title,location,url,state,snapshot,updated_at)
                VALUES(?,?,?,?,?,?,?,?,?)""", (key, job["id"], job["company"], job["title"], job["location"],
                job["url"], "discovered", encode(snapshot), now())).lastrowid
            self._transition(db, ident, "discovered", "Imported saved shortlist posting")
            if qualification["professional_evidence"]:
                self._transition(db, ident, "qualified", "Recorded qualification evidence for policy review")
            return ident

    def configure(self, name, value):
        if name == "policy":
            validate_policy(value)
            encoded = encode(value).encode()
        elif name == "verified":
            if not isinstance(value, dict) or not isinstance(value.get("answers", {}), dict):
                raise ValueError("Verified profile and answers must be objects")
            confirmations = value.get("posting_confirmations", {})
            if not isinstance(confirmations, dict) or not all(isinstance(item, dict) for item in confirmations.values()):
                raise ValueError("Posting confirmations must be objects keyed by ATS posting")
            hashes = value.get("approved_resume_hashes", [])
            if not isinstance(hashes, list) or not all(isinstance(item, str) and len(item) == 64 for item in hashes):
                raise ValueError("Approved resume versions must be SHA-256 strings")
            catalog = value.get("resume_catalog", [])
            if not isinstance(catalog, list) or any(not isinstance(entry, dict) or
                    not all(isinstance(entry.get(key), str) and entry[key].strip()
                            for key in ("role", "path", "sha256")) for entry in catalog):
                raise ValueError("Resume catalog entries require a role, path, and expected hash")
            if "us_citizen" in value and value["us_citizen"] != "Yes":
                raise ValueError("This profile’s confirmed U.S. citizenship answer is Yes")
            encoded = self.crypt(encode(value).encode())
        else:
            raise ValueError("Unknown setting")
        with self.transaction() as db:
            db.execute("INSERT OR REPLACE INTO application_settings VALUES (?,?)", (name, encoded))

    def record_verified_answer(self, ident, field_id, value):
        if not isinstance(value, str) or not value.strip():
            raise ValueError("A verified answer must be nonempty")
        with self.transaction() as db:
            row = self._row(db, ident)
            if row["state"] not in {"needs_review", "ready", "approved"} or not row["envelope"]:
                raise ValueError("Prepare the application before verifying an answer")
            envelope = json.loads(self.crypt(row["envelope"], decrypt=True))
            form = envelope["form"]
            field = next((field for field in form["fields"] if field["id"] == field_id), None)
            if field is None or field["kind"] not in {"text", "choice", "consent"}:
                raise ValueError("Unknown or unsupported answer field")
            if field["kind"] == "choice" and value not in field.get("choices", []):
                raise ValueError("Answer must exactly match an available choice value")
            if field["kind"] == "consent" and value != "Yes":
                raise ValueError("Consent may be recorded only as an explicit Yes")
            profile = self._local_setting(db, "verified")
            binding = answer_binding(form, field)
            profile.setdefault("answers", {})[binding] = value
            db.execute("INSERT OR REPLACE INTO application_settings VALUES (?,?)",
                       ("verified", self.crypt(encode(profile).encode())))
            self._transition(db, ident, "preparing", "User added a verified answer", decision=None)
            self._transition(db, ident, "needs_review", "Reprepare with the updated verified answer",
                             envelope=None, blocked=True, reasons=encode(["Reprepare with updated answers"]))

    def follow_up(self, ident, status):
        if status not in {"none", "planned", "completed"}:
            raise ValueError("Unknown follow-up status")
        with self.transaction() as db:
            row = self._row(db, ident)
            if row["state"] != "submitted":
                raise ValueError("Follow-up is available only in submission history")
            db.execute("UPDATE application_records SET follow_up=?,updated_at=? WHERE id=?", (status, now(), ident))
            db.execute("INSERT INTO application_events(application_id,state,at,note) VALUES(?,?,?,?)",
                       (ident, row["state"], now(), "Updated local follow-up status"))

    def _local_setting(self, db, name):
        row = db.execute("SELECT value FROM application_settings WHERE name=?", (name,)).fetchone()
        if not row:
            return DEFAULT_POLICY.copy() if name == "policy" else {}
        value = row["value"] if name == "policy" else self.crypt(row["value"], decrypt=True)
        return json.loads(value)

    def _setting(self, db, name):
        local = self._local_setting(db, name)
        if (name != "verified" or self.shared_profile_db is None or
                self.shared_profile_db == self.path.resolve() or not self.shared_profile_db.is_file()):
            return local
        uri = self.shared_profile_db.as_uri() + "?mode=ro"
        with closing(sqlite3.connect(uri, uri=True, timeout=10)) as shared_db:
            shared_db.row_factory = sqlite3.Row
            shared = self._local_setting(shared_db, "verified")
        return {**local, **shared, "answers": {**shared.get("answers", {}), **local.get("answers", {})}}

    def setting(self, name):
        with self.transaction() as db:
            return self._setting(db, name)

    def _row(self, db, ident):
        row = db.execute("SELECT * FROM application_records WHERE id=?", (ident,)).fetchone()
        if row is None:
            raise ValueError("Unknown application")
        return row

    def prepare(self, ident, job, qualification, form, resume, contact, *, evidence=None, selector=None):
        require_allowed_employer(job["company"], self.setting("policy")["blocked_employers"])
        key = posting_key(job["url"])
        self._require_no_external(key)
        validate_form(form, key)
        with self.transaction() as db:
            row = self._row(db, ident)
            if row["posting_key"] != key or row["state"] in {"submitting", "submitted", "withdrawn", "rejected"}:
                raise ValueError("Application is locked or the posting identity changed")
            policy = self._setting(db, "policy")
            require_allowed_employer(row["employer"], policy["blocked_employers"])
            require_allowed_employer(job["company"], policy["blocked_employers"])
            verified = {**contact, **self._setting(db, "verified"), "us_citizen": "Yes"}
            previous_browser = json.loads(row["snapshot"]).get("browser_inspection", {})
            current_digest = form.get("provenance", {}).get("payload_sha256")
            schema_changed = previous_browser.get("payload_sha256") not in (None, current_digest)
            self._transition(db, ident, "preparing",
                             "Form schema changed; previous preparation superseded" if schema_changed else
                             "Validating form and resume")
            reasons = []
            confirmation = verified.get("posting_confirmations", {}).get(key, {})
            scope = {"employer": job["company"], "role": job["title"],
                     "location": job["location"], "workflow": form["workflow"],
                     "employment_type": confirmation.get("employment_type")}
            hard, soft = policy_findings(policy, scope, qualification)
            hard_policy = bool(hard)
            answers, missing, rationale = prepare_answers(form, verified, resume, employer=job["company"])
            hard.extend(missing.values())
            proposals = propose_written_answers(form, missing, evidence or {}, selector)
            if (confirmation.get("revision") != job["revision_sha256"] or
                    confirmation.get("mandatory_skills_verified") is not True or
                    confirmation.get("eligibility_verified") is not True or not scope["employment_type"]):
                soft.append("Mandatory skills, eligibility and employment terms need individual verification")
            retired = bool(resume) and resume["sha256"] in verified.get("retired_resume_hashes", [])
            from .application_resume_standing import standing_approval
            standing = bool(resume and standing_approval(job, verified, resume))
            approved_resume = resume and not retired and (standing or (
                not verified.get("standing_resume_sources") and resume["sha256"] in verified.get("approved_resume_hashes", [])))
            if retired:
                hard.append("Selected resume version is superseded; select the current document")
            if resume is None:
                hard.append("No existing resume selected")
            elif not approved_resume:
                soft.append("Resume version requires approval for this simulation")
            if resume and not standing and (Path(resume["path"]).parent / "provenance.json").is_file():
                soft.append("Tailored draft requires review of factual questions before approval")
            if form["origin"] != "fixture":
                hard.append("Live submission has no authorized transport in this build")
            automatic = bool(policy["simulation_auto"] and not hard and not soft)
            if not automatic and not hard:
                reasons.append("Individual approval required for this prepared version")
            browser_preview = form.get("provenance", {}).get("method") == "browser-dom"
            unsupported = any(field["kind"] == "unsupported" and field["id"] in missing for field in form["fields"])
            readiness = ("BLOCKED" if hard_policy or unsupported else
                         "NEEDS_APPROVAL" if missing or resume is None or soft or not policy["simulation_auto"]
                         else "AUTO_ELIGIBLE")
            preview_version = digest(encode({"fields": form["fields"], "answers": answers,
                "resume": resume, "revision": job["revision_sha256"], "scope": scope,
                "form_fingerprint": current_digest}).encode())
            envelope = {"form": form, "preview_version": preview_version, "answers": answers, "answer_sources": rationale, "proposals": proposals,
                        "resume": resume, "prepared_at": now(),
                        "decision": "BLOCKED" if hard else "AUTO_ELIGIBLE" if automatic else "NEEDS_APPROVAL",
                        "browser_preparation": "inspected_read_only" if browser_preview else None,
                        "revision": job["revision_sha256"], "scope": scope,
                        "policy_digest": digest(encode(policy).encode()),
                        "profile_digest": digest(encode(self._setting(db, "verified")).encode()),
                        "resume_preapproved": bool(approved_resume),
                        "experience_calculation": experience_summary(verified)}
            public_summary = {}
            if browser_preview:
                public_summary = {"browser_inspection": {**form["provenance"], "field_count": len(form["fields"]),
                    "unanswered_required": len(missing), "decision": readiness}}
            if form.get("pilot"):
                from .application_pilot import readiness_summary
                public_summary["pilot_readiness"] = readiness_summary(
                    form, answers, resume, preview_version, bool(approved_resume), hard + soft + reasons,
                    verified.get("conditional_resume_approvals", {}).get(key, {}))
            previous_audit = json.loads(row["snapshot"]).get("work_interventions")
            if previous_audit:
                public_summary["work_interventions"] = previous_audit
            self._transition(db, ident, "ready" if automatic else "needs_review",
                             "Automatic simulation policy approved" if automatic else "Preparation requires review",
                             envelope=self.crypt(encode(envelope).encode()), blocked=bool(hard),
                             reasons=encode(hard + soft + reasons), decision=None,
                             employer=job["company"], title=job["title"], location=job["location"], url=job["url"],
                             snapshot=encode({**qualification, "revision": job["revision_sha256"], **public_summary}))
            if automatic:
                self._transition(db, ident, "approved", "Policy approved this prepared simulation", decision="policy")

    def approve(self, ident):
        with self.transaction() as db:
            row = self._row(db, ident)
            self._require_no_external(row["posting_key"])
            require_allowed_employer(row["employer"], self._setting(db, "policy")["blocked_employers"])
            if row["state"] not in {"needs_review", "ready"} or row["blocked"] or not row["envelope"]:
                raise ValueError("This prepared application cannot be approved until blockers are resolved")
            if not self._policy_current(db, row):
                raise ValueError("Policy changed; prepare the application again")
            self._transition(db, ident, "approved", "User approved this prepared simulation",
                             decision="individual")

    def _policy_current(self, db, row):
        envelope = json.loads(self.crypt(row["envelope"], decrypt=True))
        return (envelope["policy_digest"] == digest(encode(self._setting(db, "policy")).encode())
                and envelope["profile_digest"] == digest(encode(self._setting(db, "verified")).encode()))

    def simulate(self, ident, revision):
        with self.transaction() as db:
            row = self._row(db, ident)
            self._require_no_external(row["posting_key"])
            require_allowed_employer(row["employer"], self._setting(db, "policy")["blocked_employers"])
            if row["state"] != "approved" or row["decision"] not in {"individual", "policy"}:
                raise ValueError("Application must be ready and approved")
            envelope = json.loads(self.crypt(row["envelope"], decrypt=True))
            if envelope["form"]["origin"] != "fixture":
                raise ValueError("Simulation requires a test fixture")
            problem = None
            if envelope["revision"] != revision or not self._policy_current(db, row):
                problem = "Posting or policy changed; prepare again"
            else:
                try:
                    if attachment(envelope["resume"]["path"]) != envelope["resume"]:
                        problem = "Resume changed; prepare again"
                except (OSError, ValueError):
                    problem = "Resume no longer available; prepare again"
            if problem:
                self._transition(db, ident, "failed", problem, reasons=encode([problem]), decision=None)
            else:
                since = (datetime.now(timezone.utc) - timedelta(days=1)).isoformat()
                count = db.execute("SELECT count(*) FROM application_records WHERE submitted_at >= ?",
                                   (since,)).fetchone()[0]
                if count >= self._setting(db, "policy")["max_simulations_per_day"]:
                    raise ValueError("Daily simulation rate limit reached")
                attempt = uuid4().hex
                self._transition(db, ident, "submitting", "Started offline simulation", attempt=attempt)
                try:
                    receipt = FixtureTransport().submit(row["posting_key"], envelope, attempt)
                except (ValueError, OSError):
                    # The local fixture cannot have contacted an employer.
                    problem = "Fixture submission failed; prepare again before retrying"
                    self._transition(db, ident, "failed", problem, reasons=encode([problem]), decision=None)
                else:
                    receipt.update(resume_sha256=envelope["resume"]["sha256"],
                                   prepared_sha256=digest(encode(envelope).encode()))
                    self._transition(db, ident, "submitted", "Simulation completed; no ATS contacted",
                                     receipt=encode(receipt), submitted_at=now())
        if problem:
            raise ValueError(problem)
        return receipt

    def review(self, ident, action):
        with self.transaction() as db:
            row = self._row(db, ident)
            if row["state"] not in {"needs_review", "ready", "approved"}:
                raise ValueError("Application is not in the review queue")
            if action == "reject":
                self._transition(db, ident, "rejected", "User rejected application", decision=None)
            elif action == "request-changes":
                if row["state"] != "needs_review":
                    self._transition(db, ident, "preparing", "User requested changes", decision=None)
                    self._transition(db, ident, "needs_review", "Reprepare for renewed approval",
                                     envelope=None, blocked=True)
                else:
                    self._transition(db, ident, "preparing", "User requested changes")
                    self._transition(db, ident, "needs_review", "Reprepare for renewed approval",
                                     envelope=None, blocked=True)
            else:
                raise ValueError("Unknown review action")

    def hold(self, ident, reason, *, retryable=False):
        with self.transaction() as db:
            row = self._row(db, ident)
            allowed = {"discovered", "qualified", "retryable", "failed"}
            if retryable and not row["envelope"]:
                allowed.add("needs_review")
            if row["state"] not in allowed:
                return
            self._transition(db, ident, "preparing", "Checked preparation prerequisites")
            self._transition(db, ident, "retryable" if retryable else "needs_review",
                             reason, blocked=True, reasons=encode([reason]))

    def withdraw(self, ident):
        with self.transaction() as db:
            row = self._row(db, ident)
            if row["state"] in {"submitted", "submitting", "withdrawn"}:
                raise ValueError("Only pending applications can be withdrawn locally")
            self._transition(db, ident, "withdrawn", "User withdrew local application")

    def save_intervention_audit(self, ident, report):
        with self.transaction() as db:
            row = self._row(db, ident)
            snapshot = json.loads(row["snapshot"])
            if snapshot.get("work_interventions") == report:
                return
            snapshot["work_interventions"] = report
            db.execute("UPDATE application_records SET snapshot=? WHERE id=?", (encode(snapshot), ident))
            db.execute("INSERT INTO application_events(application_id,state,at,note) VALUES(?,?,?,?)",
                       (ident, row["state"], now(), "Recorded classified Work interventions; answers protected"))

    def dashboard_rows(self):
        with self.transaction() as db:
            blocked = self._setting(db, "policy")["blocked_employers"]
            return [dict(row) for row in db.execute("""
                SELECT id, posting_key, employer, title, location, state, blocked, updated_at,
                       snapshot, receipt, envelope IS NOT NULL AS has_preview
                FROM application_records ORDER BY updated_at DESC, id DESC
            """) if not employer_excluded(row["employer"], blocked) or row["state"] in {"submitted", "withdrawn", "rejected", "failed"}]

    def acknowledge_pilot(self, ident, version):
        with self.transaction() as db:
            row = self._row(db, ident)
            self._require_no_external(row["posting_key"])
            require_allowed_employer(row["employer"], self._setting(db, "policy")["blocked_employers"])
            summary = json.loads(row["snapshot"]).get("pilot_readiness", {})
            if (row["state"] != "needs_review" or not row["envelope"] or
                    summary.get("application_version") != version):
                raise ValueError("Pilot version changed or is unavailable; reopen the readiness report")
            if not self._policy_current(db, row):
                raise ValueError("Verified profile or policy changed; prepare the pilot again")
            envelope = json.loads(self.crypt(row["envelope"], decrypt=True))
            resume = envelope.get("resume")
            if resume and attachment(resume["path"])["sha256"] != resume["sha256"]:
                raise ValueError("Selected resume changed; prepare the pilot again")
            note = "Local readiness reviewed (no dispatch authorization): " + version
            if not db.execute("SELECT 1 FROM application_events WHERE application_id=? AND note=?", (ident, note)).fetchone():
                db.execute("INSERT INTO application_events(application_id,state,at,note) VALUES(?,?,?,?)",
                           (ident, row["state"], now(), note))

    def view(self, ident=None, *, state=None, private=False):
        with self.transaction() as db:
            if ident is None:
                rows = db.execute("""SELECT id, employer, title, location, state, decision, reasons, receipt
                    FROM application_records WHERE (? IS NULL OR state=?) ORDER BY id DESC""",
                    (state, state)).fetchall()
                blocked = self._setting(db, "policy")["blocked_employers"]
                return [dict(row) for row in rows if not employer_excluded(row["employer"], blocked)
                        or row["state"] in {"submitted", "withdrawn", "rejected", "failed"}]
            result = dict(self._row(db, ident))
            external = self.external_status(result["posting_key"])
            if external:
                result["external_status"] = external["status"]
            envelope = result.pop("envelope")
            result["envelope_present"] = envelope is not None
            if private and envelope:
                result["prepared"] = json.loads(self.crypt(envelope, decrypt=True))
            result["events"] = [dict(event) for event in db.execute(
                "SELECT state,at,note FROM application_events WHERE application_id=? ORDER BY id", (ident,))]
            return result


def policy_findings(policy, scope, qualification):
    hard, soft = [], []
    if employer_excluded(scope["employer"], policy["blocked_employers"]):
        hard.append("Employer explicitly blocked")
    for flag in qualification["explicit_eligibility_flags"]:
        category = flag["category"]
        if category != "citizenship" or "u.s." not in flag["excerpt"].lower():
            hard.append(f"Unresolved eligibility requirement: {category}")
    if not qualification["professional_evidence"]:
        hard.append("No documented professional match")
    if qualification["seniority_review"]:
        soft.append("Seniority requires individual review")
    if qualification["mentioned_but_not_documented"]:
        soft.append("Confirm whether undocumented posting mentions are mandatory")
    if (qualification["discovery_score"] < policy["min_discovery_score"] or
            qualification["evidence_priority_points"] < policy["min_evidence_points"]):
        soft.append("Match falls below automatic authorization thresholds")
    if scope not in policy["scope"]:
        soft.append("Employer, role, location or workflow falls outside automatic authorization")
    return hard, soft
