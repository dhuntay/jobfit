"""Candidate-controlled browser modes and a durable attempt journal."""
from contextlib import closing, contextmanager
from dataclasses import dataclass, asdict
from datetime import datetime, timezone
from enum import Enum
import json
from pathlib import Path
import re
import sqlite3
from urllib.parse import urlsplit
from uuid import uuid4

from .application_launch_gate import LIVE_KILL_SWITCH
from .employer_exclusions import require_allowed_employer


class Mode(str, Enum):
    READ_ONLY = "READ_ONLY"
    LOCAL_REHEARSAL = "LOCAL_REHEARSAL"
    AUTHORIZED_BROWSER = "AUTHORIZED_BROWSER"
    FINAL_SUBMISSION = "FINAL_SUBMISSION"


@dataclass(frozen=True)
class Preparation:
    posting: str
    employer: str
    workflow: str
    form_hash: str
    resume_hash: str
    answer_hash: str
    version: str


@dataclass(frozen=True)
class Permission:
    preparation: Preparation
    mode: Mode
    attempt: str | None = None


def validate_mode(mode, preparation, *, permission=None, attempt=None,
                  allowlist=(), external=None, final_enabled=False, standing_guard=None):
    require_allowed_employer(preparation.employer)
    held = external.lookup(preparation.posting) if external else None
    own_reservation = (held and mode is Mode.FINAL_SUBMISSION and attempt
                       and held.get("attempt") == attempt and held["status"] == "RECONCILIATION_REQUIRED")
    if held and not own_reservation:
        raise ValueError("External submission or reconciliation hold protects this posting")
    if mode in {Mode.READ_ONLY, Mode.LOCAL_REHEARSAL}:
        return
    if (preparation.employer, preparation.workflow) not in allowlist:
        raise ValueError("Employer and browser workflow are not approved")
    if permission != Permission(preparation, mode, attempt if mode is Mode.FINAL_SUBMISSION else None):
        raise ValueError("Explicit permission for this exact version and action is required")
    if mode is Mode.FINAL_SUBMISSION:
        if not attempt or not final_enabled or (LIVE_KILL_SWITCH and standing_guard is None):
            raise ValueError("Final submission is disabled")
        if standing_guard is not None:
            standing_guard()


class AttemptJournal:
    """Production and synthetic entries have distinct namespaces and receipt types."""
    def __init__(self, path):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self.transaction() as db:
            db.execute("""CREATE TABLE IF NOT EXISTS controlled_attempts(
                token TEXT PRIMARY KEY, namespace TEXT NOT NULL, posting TEXT NOT NULL,
                binding TEXT NOT NULL, state TEXT NOT NULL, updated TEXT NOT NULL, receipt TEXT)""")
            db.execute("""CREATE UNIQUE INDEX IF NOT EXISTS active_controlled_attempt
                ON controlled_attempts(namespace, posting)
                WHERE state IN ('reserved','dispatching','uncertain','confirmed')""")

    @contextmanager
    def transaction(self):
        with closing(sqlite3.connect(self.path, timeout=15)) as db, db:
            db.row_factory = sqlite3.Row
            db.execute("BEGIN IMMEDIATE")
            yield db

    def reserve(self, preparation, *, namespace, external=None):
        if namespace not in {"fixture", "live"}:
            raise ValueError("Unknown attempt namespace")
        require_allowed_employer(preparation.employer)
        if external and external.lookup(preparation.posting):
            raise ValueError("External submission or reconciliation hold protects this posting")
        binding = json.dumps(asdict(preparation), sort_keys=True)
        with self.transaction() as db:
            row = db.execute("""SELECT * FROM controlled_attempts WHERE namespace=? AND posting=?
                AND state IN ('reserved','dispatching','uncertain','confirmed')""",
                (namespace, preparation.posting)).fetchone()
            if row:
                if row["state"] == "confirmed" and row["binding"] == binding and namespace == "fixture":
                    return row["token"], json.loads(row["receipt"])
                raise ValueError("A posting attempt is reserved, confirmed, or requires reconciliation")
            attempt = uuid4().hex
            db.execute("INSERT INTO controlled_attempts VALUES (?,?,?,?,'reserved',?,NULL)",
                       (attempt, namespace, preparation.posting, binding, timestamp()))
            return attempt, None

    def get(self, token):
        with self.transaction() as db:
            row = db.execute("SELECT * FROM controlled_attempts WHERE token=?", (token,)).fetchone()
            if row is None:
                raise ValueError("Unknown attempt")
            return dict(row)

    def latest(self, posting):
        with self.transaction() as db:
            return [dict(row) for row in db.execute(
                "SELECT * FROM controlled_attempts WHERE posting=? ORDER BY updated DESC", (posting,))]

    def transition(self, token, expected, state, receipt=None):
        legal = {"reserved": {"dispatching", "cancelled_before_dispatch"},
                 "dispatching": {"uncertain", "confirmed"}, "uncertain": {"confirmed"}}
        if state not in legal.get(expected, set()) or (state == "confirmed" and not receipt):
            raise ValueError("Illegal attempt state transition")
        with self.transaction() as db:
            changed = db.execute("""UPDATE controlled_attempts SET state=?,updated=?,receipt=?
                WHERE token=? AND state=?""", (state, timestamp(), json.dumps(receipt) if receipt else None,
                                               token, expected))
            if changed.rowcount != 1:
                raise ValueError("Attempt state changed; do not repeat the action")

    def reconcile(self, token, evidence, verifier):
        row = self.get(token)
        if row["state"] not in {"dispatching", "uncertain"}:
            raise ValueError("Attempt is not awaiting reconciliation")
        receipt = verifier(row, evidence)
        self.transition(token, row["state"], "confirmed", receipt)
        return receipt


def attempt_history(path, posting):
    path = Path(path)
    if not path.is_file():
        return []
    with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True, timeout=10)) as db:
        db.row_factory = sqlite3.Row
        return [dict(row) for row in db.execute(
            "SELECT token,namespace,state,updated,receipt FROM controlled_attempts WHERE posting=? ORDER BY updated DESC",
            (posting,))]


def timestamp():
    return datetime.now(timezone.utc).isoformat()


def verify_fixture(row, evidence):
    prep = json.loads(row["binding"])
    if (row["namespace"] != "fixture" or not isinstance(evidence, dict)
            or evidence.get("attempt") != row["token"] or evidence.get("version") != prep["version"]
            or evidence.get("receipt") != "FIXTURE-" + row["token"]
            or evidence.get("external_contact") is not False
            or evidence.get("validated") is not True):
        raise ValueError("No trustworthy confirmation for this synthetic attempt")
    return evidence


def verify_hosted(row, evidence, trusted_observation):
    """Check a Greenhouse acceptance observation from a trusted, attempt-bound observer."""
    prep = json.loads(row["binding"])
    if prep["workflow"] == "lever-employer-postings-api":
        return verify_lever(row, prep, evidence, trusted_observation)
    key = re.fullmatch(r"greenhouse:([a-z0-9_.-]+):(\d+)", prep["posting"])
    if row["namespace"] != "live" or not isinstance(evidence, dict) or not key:
        raise ValueError("An official URL alone is not acceptance evidence")
    try:
        url = urlsplit(str(evidence.get("confirmation_url", "")))
    except ValueError as exc:
        raise ValueError("An official URL alone is not acceptance evidence") from exc
    board, posting = key.groups()
    if (evidence.get("mode") != "live" or evidence.get("attempt") != row["token"]
            or evidence.get("version") != prep["version"] or evidence.get("posting") != prep["posting"]
            or any(evidence.get(key) != prep[key] for key in ("form_hash", "resume_hash", "answer_hash"))
            or evidence.get("http_status") != 200
            or url.scheme != "https" or url.netloc != "job-boards.greenhouse.io"
            or url.path != f"/{board}/jobs/{posting}/confirmation" or url.query or url.fragment
            or evidence.get("confirmation_text") != "Thank you for your application."
            or not re.fullmatch(r"[0-9a-f]{64}", str(evidence.get("evidence_reference", "")))
            or trusted_observation(evidence) is not True):
        raise ValueError("An official URL alone is not acceptance evidence")
    return {key: evidence[key] for key in
            ("mode", "attempt", "version", "posting", "form_hash", "resume_hash", "answer_hash", "confirmation_url",
             "confirmation_text", "evidence_reference")}


def verify_lever(row, prep, evidence, trusted_observation):
    from uuid import UUID
    if (row["namespace"] != "live" or not isinstance(evidence, dict)
            or evidence.get("mode") != "live" or evidence.get("http_status") != 200
            or evidence.get("attempt") != row["token"]
            or not prep["posting"].startswith(("lever:", "lever-eu:"))
            or any(evidence.get(key) != prep[key] for key in
                   ("posting", "version", "form_hash", "resume_hash", "answer_hash"))
            or not re.fullmatch(r"[0-9a-f]{64}", str(evidence.get("evidence_reference", "")))):
        raise ValueError("No trustworthy Lever acceptance for this attempt")
    try:
        application_id = str(UUID(evidence["application_id"]))
    except (KeyError, ValueError, AttributeError, TypeError) as exc:
        raise ValueError("No trustworthy Lever application ID") from exc
    if application_id != evidence["application_id"] or trusted_observation(evidence) is not True:
        raise ValueError("No trustworthy Lever acceptance for this attempt")
    return {key: evidence[key] for key in
            ("mode", "attempt", "posting", "version", "form_hash", "resume_hash", "answer_hash",
             "application_id", "evidence_reference")}


def reconcile_live(journal, external, attempt, evidence, trusted_observation):
    """Reconcile a possible dispatch after restart while retaining the global duplicate hold."""
    row = journal.get(attempt)
    claim = external.lookup(row["posting"])
    if not claim or claim.get("attempt") != attempt:
        raise ValueError("A matching global submission reservation is required")
    observer = lambda saved, observed: verify_hosted(saved, observed, trusted_observation)
    if row["state"] == "confirmed":
        receipt = json.loads(row["receipt"])
        if observer(row, evidence) != receipt:
            raise ValueError("Observed receipt differs from the saved confirmation")
    else:
        receipt = journal.reconcile(attempt, evidence, observer)
    external.confirm_controlled(row["posting"], attempt)
    return receipt


def run_fixture(journal, preparation, transport, *, external=None):
    validate_mode(Mode.LOCAL_REHEARSAL, preparation, external=external)
    attempt, existing = journal.reserve(preparation, namespace="fixture", external=external)
    if existing:
        return existing
    journal.transition(attempt, "reserved", "dispatching")
    try:
        evidence = transport(attempt)
        return journal.reconcile(attempt, evidence, verify_fixture)
    except Exception:
        journal.transition(attempt, "dispatching", "uncertain")
        raise ValueError("Possible dispatch or missing receipt. Reconcile; do not retry.") from None


def reserve_live(journal, preparation, *, permission, allowlist, external):
    if external is None:
        raise ValueError("A shared submission registry is required")
    validate_mode(Mode.AUTHORIZED_BROWSER, preparation, permission=permission, allowlist=allowlist, external=external)
    token, _ = journal.reserve(preparation, namespace="live", external=external)
    try:
        external.claim_controlled(preparation.posting, token)
    except (ValueError, sqlite3.Error):
        journal.transition(token, "reserved", "cancelled_before_dispatch")
        raise
    return token


def run_browser_write(mode, preparation, *, permission=None, attempt=None, allowlist=(), external=None, adapter=None):
    validate_mode(mode, preparation, permission=permission, attempt=attempt,
                  allowlist=allowlist, external=external)
    if adapter is None or mode is not Mode.AUTHORIZED_BROWSER:
        raise ValueError("No employer write transport is installed in this development build")
    if adapter.inspect_fingerprint() != preparation.form_hash:
        raise ValueError("The hosted form changed; prepare and authorize the new schema")
    return adapter.fill_verified(preparation)


def dispatch_live(journal, preparation, *, permission, attempt, allowlist, external,
                  final_enabled=False, adapter=None, before_dispatch=None, standing_guard=None):
    """Dispatch once through a future permitted adapter, then authenticate its receipt."""
    validate_mode(Mode.FINAL_SUBMISSION, preparation, permission=permission, attempt=attempt,
                  allowlist=allowlist, external=external, final_enabled=final_enabled, standing_guard=standing_guard)
    row = journal.get(attempt)
    if (row["namespace"] != "live" or row["state"] != "reserved"
            or json.loads(row["binding"]) != asdict(preparation)):
        raise ValueError("A matching reserved live attempt is required")
    if adapter is None or external is None:
        raise ValueError("A permitted employer transport and the duplicate registry are required")
    if adapter.inspect_fingerprint() != preparation.form_hash:
        raise ValueError("The hosted form changed; prepare and authorize the new schema")
    validate_mode(Mode.FINAL_SUBMISSION, preparation, permission=permission, attempt=attempt,
                  allowlist=allowlist, external=external, final_enabled=final_enabled, standing_guard=standing_guard)
    claim = external.lookup(preparation.posting)
    if not claim or claim.get("attempt") != attempt:
        raise ValueError("A matching global submission reservation is required")
    if before_dispatch is not None:
        before_dispatch()
    journal.transition(attempt, "reserved", "dispatching")
    try:
        evidence = adapter.submit_once(preparation, attempt)
        receipt = journal.reconcile(attempt, evidence, lambda saved, observed: verify_hosted(
            saved, observed, adapter.authenticate_receipt))
    except Exception:
        journal.transition(attempt, "dispatching", "uncertain")
        raise ValueError("Possible live submission. Reconcile; do not retry.") from None
    external.confirm_controlled(preparation.posting, attempt)
    return receipt
