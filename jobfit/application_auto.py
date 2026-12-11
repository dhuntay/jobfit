"""Continuous, separately authorized application intake and dispatch."""
from contextlib import closing, contextmanager
from dataclasses import asdict
from datetime import datetime, timedelta, timezone
import hashlib
import json
from pathlib import Path
import sqlite3
from uuid import uuid4
from zoneinfo import ZoneInfo

from . import application_launch_gate
from .application_agent import encode
from .application_controlled_browser import Mode, Permission, dispatch_live, reserve_live, run_browser_write
from .employer_exclusions import employer_excluded

STATES = ("QUEUED", "PROCESSING", "SUBMITTED", "NEEDS_REVIEW", "FAILED", "UNSUPPORTED",
          "RECONCILIATION_REQUIRED", "SKIPPED")
INSTALLED_TRANSPORTS = {}  # Exact posting keys with permitted, verified transports.
LEASE_MINUTES = 15
EASTERN = ZoneInfo("America/New_York")
DEFAULT = {"start": "08:00", "end": "20:00", "scope": [], "min_priority": 1,
           "employer_cooldown_minutes": {}, "pilot": None}


class ReviewRequired(ValueError):
    """The adapter needs a verified answer, eligibility review, or candidate handoff."""


def current_time():
    return datetime.now(timezone.utc)


def clock_window(policy, now):
    local = now.astimezone(EASTERN).strftime("%H:%M")
    return policy["start"] <= local < policy["end"]


def policy_digest(policy):
    return hashlib.sha256(encode(policy).encode()).hexdigest()


def validate_policy(policy):
    if not isinstance(policy, dict) or set(policy) != set(DEFAULT):
        raise ValueError("Policy must define start, end, scope, min_priority, employer_cooldown_minutes and pilot")
    for field in ("start", "end"):
        try:
            if datetime.strptime(policy[field], "%H:%M").strftime("%H:%M") != policy[field]:
                raise ValueError()
        except (TypeError, ValueError):
            raise ValueError("Operating hours use Eastern HH:MM") from None
    if policy["start"] >= policy["end"] or type(policy["min_priority"]) is not int or policy["min_priority"] < 1:
        raise ValueError("Invalid operating window or qualification minimum")
    if not isinstance(policy["scope"], list) or any(not isinstance(row, dict) or
            set(row) != {"employer", "title", "location", "workflow", "resume_sha256"} or
            any(not isinstance(v, str) or not v.strip() or "*" in v for v in row.values()) or
            len(row["resume_sha256"]) != 64 or any(c not in "0123456789abcdef" for c in row["resume_sha256"])
            for row in policy["scope"]):
        raise ValueError("Scope requires exact employer, title, location, workflow and approved resume SHA-256")
    if not isinstance(policy["employer_cooldown_minutes"], dict) or any(
            not isinstance(k, str) or not k.strip() or type(v) is not int or not 0 <= v <= 10080
            for k, v in policy["employer_cooldown_minutes"].items()):
        raise ValueError("Employer cooldowns must be in minutes, from 0 to 10080")
    if policy["pilot"] is not None and (not isinstance(policy["pilot"], str) or not policy["pilot"].strip()):
        raise ValueError("Pilot must be an exact posting key or null")
    return policy


def classify(job, key, qualification, registry, policy, transports, *, verified=None):
    provider = key.split(":", 1)[0]
    hold = registry.lookup(key)
    adapter = transports.get(key)
    if employer_excluded(job["company"]):
        return "SKIPPED", "Employer is permanently excluded", None
    if hold:
        if hold["status"] == "RECONCILIATION_REQUIRED":
            return "RECONCILIATION_REQUIRED", "The global registry requires reconciliation", None
        return "SKIPPED", "Protected by the global submission registry", None
    if any(flag["category"] != "citizenship" or "u.s." not in flag["excerpt"].casefold()
           or (verified or {}).get("us_citizen") != "Yes" for flag in qualification["explicit_eligibility_flags"]):
        return "NEEDS_REVIEW", "Check the posting's mandatory eligibility conditions", None
    if not qualification["professional_evidence"] or qualification["evidence_priority_points"] < policy["min_priority"]:
        return "SKIPPED", "Below the allowed qualification threshold", None
    if not adapter:
        reason = {
            "greenhouse": "No permission-verified hosted writer and authoritative receipt observer for this posting",
            "lever": "No permitted Lever submission transport and verified screening schema",
            "ashby": "No permitted Ashby hosted writer and authoritative receipt observer",
        }.get(provider, "Workday sign-in and screening require candidate handoff"
              if "myworkdayjobs.com/" in key else "No permitted ATS submission workflow")
        return "UNSUPPORTED", reason, None
    try:
        prepared = adapter.load_eligible_preparation(job, qualification)
        if prepared.posting != key or prepared.employer != job["company"]:
            raise ReviewRequired("Prepared application does not match the posting")
    except ReviewRequired as exc:
        return "NEEDS_REVIEW", str(exc), None
    scope = {"employer": job["company"], "title": job["title"], "location": job["location"],
             "workflow": prepared.workflow, "resume_sha256": prepared.resume_hash}
    if scope not in policy["scope"] and hasattr(adapter, "policy_resume_hash"):
        try:
            scope["resume_sha256"] = adapter.policy_resume_hash(prepared)
        except ReviewRequired as exc:
            return "NEEDS_REVIEW", str(exc), None
    if scope not in policy["scope"]:
        return "SKIPPED", "Outside verified employment and resume policy scope", None
    return "QUEUED", "Current eligible application and permitted workflow", asdict(prepared)


class AutoQueue:
    def __init__(self, path):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self.transaction() as db:
            db.execute("""CREATE TABLE IF NOT EXISTS continuous_config (
                id INTEGER PRIMARY KEY CHECK(id=1), policy TEXT NOT NULL, approval TEXT, pilot_approval TEXT,
                stopped INTEGER NOT NULL, heartbeat TEXT, activation_at TEXT)""")
            db.execute("INSERT OR IGNORE INTO continuous_config VALUES (1,?,NULL,NULL,0,NULL,NULL)", (encode(DEFAULT),))
            db.execute("""CREATE TABLE IF NOT EXISTS standing_authorizations (
                id INTEGER PRIMARY KEY CHECK(id=1), policy_sha256 TEXT NOT NULL,
                register_accounts INTEGER NOT NULL, granted_at TEXT NOT NULL, revoked_at TEXT)""")
            db.execute("""CREATE TABLE IF NOT EXISTS opportunities (
                posting TEXT PRIMARY KEY, discovery_id INTEGER NOT NULL, employer TEXT NOT NULL, title TEXT NOT NULL,
                location TEXT NOT NULL, url TEXT NOT NULL, revision TEXT NOT NULL, priority INTEGER NOT NULL,
                state TEXT NOT NULL, reason TEXT NOT NULL, binding TEXT, created TEXT NOT NULL,
                lease TEXT, started TEXT, receipt TEXT, updated TEXT NOT NULL)""")

    @contextmanager
    def transaction(self):
        with closing(sqlite3.connect(self.path, timeout=15)) as db, db:
            db.row_factory = sqlite3.Row
            db.execute("BEGIN IMMEDIATE")
            yield db

    def config(self, db):
        row = db.execute("""SELECT config.*, grant_row.policy_sha256 AS standing_digest,
                          grant_row.register_accounts AS standing_accounts, grant_row.granted_at AS standing_since
                          FROM continuous_config config LEFT JOIN standing_authorizations grant_row
                          ON config.id=grant_row.id AND grant_row.revoked_at IS NULL WHERE config.id=1""").fetchone()
        return row, json.loads(row["policy"])

    def configure(self, policy):
        packed = encode(validate_policy(policy))
        with self.transaction() as db:
            changed = db.execute("""UPDATE continuous_config SET policy=?,approval=NULL,pilot_approval=NULL,activation_at=NULL
                          WHERE id=1 AND policy<>?""", (packed, packed))
            if changed.rowcount:
                db.execute("UPDATE standing_authorizations SET revoked_at=? WHERE revoked_at IS NULL",
                           (current_time().isoformat(),))

    def grant_standing(self, digest, *, register_accounts=False):
        with self.transaction() as db:
            control, policy = self.config(db)
            if digest != policy_digest(policy):
                raise ValueError("Standing authorization must match the exact current policy")
            if control["standing_digest"] == digest and bool(control["standing_accounts"]) == register_accounts:
                return
            db.execute("""INSERT INTO standing_authorizations VALUES (1,?,?,?,NULL)
                ON CONFLICT(id) DO UPDATE SET policy_sha256=excluded.policy_sha256,
                register_accounts=excluded.register_accounts,granted_at=excluded.granted_at,revoked_at=NULL""",
                (digest, int(register_accounts), current_time().isoformat()))

    def revoke(self):
        with self.transaction() as db:
            db.execute("UPDATE standing_authorizations SET revoked_at=? WHERE revoked_at IS NULL",
                       (current_time().isoformat(),))
            db.execute("UPDATE continuous_config SET approval=NULL,pilot_approval=NULL,activation_at=NULL,stopped=1")

    def authorize(self, digest, *, pilot=False, transports=INSTALLED_TRANSPORTS):
        with self.transaction() as db:
            _, policy = self.config(db)
            if digest != policy_digest(policy):
                raise ValueError("Approval must match the exact current policy SHA-256")
            key = policy["pilot"]
            if application_launch_gate.LIVE_KILL_SWITCH or not key or key not in transports:
                raise ValueError("Live switch or permission-verified pilot transport is unavailable")
            row = db.execute("SELECT state,binding,receipt FROM opportunities WHERE posting=?", (key,)).fetchone()
            if pilot:
                if not row or row["state"] != "QUEUED" or not row["binding"]:
                    raise ValueError("The exact pilot needs an eligible, approved preparation")
                db.execute("UPDATE continuous_config SET pilot_approval=? WHERE id=1", (row["binding"],))
            else:
                if not row or row["state"] != "SUBMITTED" or not row["receipt"]:
                    raise ValueError("A verified real pilot receipt must precede continuous activation")
                db.execute("UPDATE continuous_config SET approval=?, activation_at=COALESCE(activation_at,?) WHERE id=1",
                           (digest, current_time().isoformat()))

    def set_stopped(self, stopped):
        with self.transaction() as db:
            db.execute("UPDATE continuous_config SET stopped=? WHERE id=1", (int(stopped),))

    def reconcile_lease(self, db, now):
        cutoff = (now - timedelta(minutes=LEASE_MINUTES)).isoformat()
        db.execute("""UPDATE opportunities SET state='RECONCILIATION_REQUIRED',lease=NULL,updated=?,
            reason='Worker interrupted; check actual outcome before another attempt'
            WHERE state='PROCESSING' AND started < ?""", (now.isoformat(), cutoff))

    def sync(self, listings, registry, *, transports=INSTALLED_TRANSPORTS, verified=None):
        with self.transaction() as db:
            control, policy = self.config(db)
        now = current_time().isoformat()
        rows = []
        for job, key, qualification in listings:
            try:
                state, reason, binding = classify(job, key, qualification, registry, policy, transports,
                                                 verified=verified)
            except Exception:
                state, reason, binding = "FAILED", "Could not check this posting's preparation", None
            rows.append((key, job["id"], job["company"], job["title"], job["location"], job["url"],
                         job["revision_sha256"], qualification["evidence_priority_points"], state, reason,
                         encode(binding) if binding else None, now,
                         job.get("first_seen_utc", now)))
        with self.transaction() as db:
            latest, _ = self.config(db)
            if latest["policy"] != control["policy"]:
                return
            db.execute("UPDATE continuous_config SET heartbeat=? WHERE id=1", (now,))
            for *values, seen in rows:
                if control["activation_at"] and values[0] != policy["pilot"] and seen < control["activation_at"]:
                    continue  # Standing approval applies to newly discovered work; old backlog needs review.
                db.execute("""INSERT INTO opportunities VALUES (?,?,?,?,?,?,?,?,?,?,?,?,NULL,NULL,NULL,?)
                    ON CONFLICT(posting) DO UPDATE SET discovery_id=excluded.discovery_id,
                    employer=excluded.employer,title=excluded.title,location=excluded.location,url=excluded.url,
                    revision=excluded.revision, priority=excluded.priority, state=excluded.state,
                    reason=excluded.reason,binding=excluded.binding,updated=excluded.updated
                    WHERE opportunities.state NOT IN ('PROCESSING','SUBMITTED','RECONCILIATION_REQUIRED')
                    AND NOT (opportunities.state='NEEDS_REVIEW' AND opportunities.reason LIKE 'Account review:%')
                    AND (opportunities.state!='FAILED' OR opportunities.revision!=excluded.revision
                         OR opportunities.binding IS NOT excluded.binding)
                    AND (opportunities.revision!=excluded.revision OR opportunities.priority!=excluded.priority
                         OR opportunities.state!=excluded.state OR opportunities.reason!=excluded.reason
                         OR opportunities.binding IS NOT excluded.binding)""", (*values, now))

    def status(self):
        with self.transaction() as db:
            control, policy = self.config(db)
            jobs = [dict(row) for row in db.execute(
                "SELECT * FROM opportunities ORDER BY priority DESC,created,posting")]
        for job in jobs:
            for key in ("receipt", "binding"):
                job[key] = json.loads(job[key]) if job[key] else None
        return {"stopped": bool(control["stopped"]), "heartbeat": control["heartbeat"], "policy": policy,
                "policy_sha256": policy_digest(policy), "approved": control["approval"] == policy_digest(policy),
                "pilot_authorized": bool(control["pilot_approval"]),
                "standing_authorized": control["standing_digest"] == policy_digest(policy),
                "account_registration_authorized": bool(control["standing_accounts"]),
                "approved_scope_count": len(policy["scope"]),
                "in_operating_hours": clock_window(policy, current_time()),
                "live_switch_enabled": not application_launch_gate.LIVE_KILL_SWITCH,
                "transport_count": len(INSTALLED_TRANSPORTS), "jobs": jobs,
                "counts": {state: sum(job["state"] == state for job in jobs) for state in STATES}}

    def claim_next(self, *, permitted_transport_available=False):
        now = current_time()
        with self.transaction() as db:
            self.reconcile_lease(db, now)
            control, policy = self.config(db)
            standing = (permitted_transport_available and policy["scope"]
                        and control["standing_digest"] == policy_digest(policy))
            if ((application_launch_gate.LIVE_KILL_SWITCH and not standing)
                    or control["stopped"] or not clock_window(policy, now)
                    or db.execute("SELECT 1 FROM opportunities WHERE state='PROCESSING'").fetchone()):
                return None
            for job in db.execute("SELECT * FROM opportunities WHERE state='QUEUED' ORDER BY priority DESC,created"):
                if not self.allowed(control, policy, job):
                    continue
                if self.cooldown(db, policy, job, now):
                    continue
                lease = uuid4().hex
                db.execute("UPDATE opportunities SET state='PROCESSING',lease=?,started=? WHERE posting=?",
                           (lease, now.isoformat(), job["posting"]))
                return dict(job), lease, policy
        return None

    @staticmethod
    def allowed(control, policy, job):
        if control["standing_digest"] == policy_digest(policy):
            return job["created"] >= control["standing_since"]
        if job["posting"] == policy["pilot"]:
            return control["pilot_approval"] is not None and control["pilot_approval"] == job["binding"]
        return (control["approval"] == policy_digest(policy) and control["activation_at"]
                and job["created"] >= control["activation_at"])

    @staticmethod
    def cooldown(db, policy, job, now):
        minutes = policy["employer_cooldown_minutes"].get(job["employer"], 0)
        if not minutes:
            return False
        return bool(db.execute("""SELECT 1 FROM opportunities WHERE employer=? COLLATE NOCASE
            AND posting<>? AND started>=? AND state IN ('SUBMITTED','RECONCILIATION_REQUIRED') LIMIT 1""",
            (job["employer"], job["posting"], (now - timedelta(minutes=minutes)).isoformat())).fetchone())

    def check_dispatch(self, job, lease, policy, *, require_standing=False):
        now = current_time()
        with self.transaction() as db:
            control, current = self.config(db)
            standing = bool(current["scope"] and control["standing_digest"] == policy_digest(current))
            if (current != policy or control["stopped"] or (require_standing and not standing)
                    or (application_launch_gate.LIVE_KILL_SWITCH and not standing)
                    or not clock_window(current, now) or not self.allowed(control, current, job)
                    or not db.execute("""SELECT 1 FROM opportunities WHERE posting=? AND lease=?
                        AND state='PROCESSING'""", (job["posting"], lease)).fetchone()):
                raise ReviewRequired("Policy, hours, stop control, or worker lease blocked dispatch")

    def check_account(self, job, lease, policy):
        self.check_dispatch(job, lease, policy)
        with self.transaction() as db:
            control, current = self.config(db)
            if current != policy or control["stopped"] or not control["standing_accounts"] or (
                control["standing_digest"] != policy_digest(policy)
            ):
                raise ReviewRequired("Standing authorization does not cover employer account registration")

    def finish(self, job, lease, state, reason, receipt=None):
        if state not in {*STATES} - {"QUEUED", "PROCESSING"} or (state == "SUBMITTED") != bool(receipt):
            raise ValueError("Invalid outcome or receipt")
        with self.transaction() as db:
            result = db.execute("""UPDATE opportunities SET state=?,reason=?,receipt=?,lease=NULL,updated=?
                WHERE posting=? AND lease=? AND state='PROCESSING'""",
                (state, reason, encode(receipt) if receipt else None, current_time().isoformat(), job["posting"], lease))
            return result.rowcount == 1

    def resume_account_review(self, posting):
        with self.transaction() as db:
            row = db.execute("""UPDATE opportunities SET reason='Recheck requested after candidate action'
                WHERE posting=? AND state='NEEDS_REVIEW' AND reason LIKE 'Account review:%'""", (posting,))
            if row.rowcount != 1:
                raise ValueError("No paused account review for that posting")


def process_next(queue, registry, journal, load_job, transports=INSTALLED_TRANSPORTS, *, verified=None):
    claimed = queue.claim_next(permitted_transport_available=bool(transports))
    if claimed is None:
        return False
    saved, lease, policy = claimed
    key = saved["posting"]
    outcome, reason, receipt, attempt = "FAILED", "Technical failure before dispatch", None, None
    adapter = None
    try:
        current = load_job(saved["discovery_id"])
        if not current:
            outcome, reason = "SKIPPED", "Posting is no longer shortlisted"
        else:
            job, live_key, qualification = current
            outcome, reason, binding = classify(job, live_key, qualification, registry, policy, transports,
                                                verified=verified)
            if outcome == "QUEUED":
                if live_key != key or job["revision_sha256"] != saved["revision"] or encode(binding) != saved["binding"]:
                    raise ReviewRequired("Posting or verified preparation changed; recheck its application")
                adapter = transports[key]
                from .application_controlled_browser import Preparation
                prepared = Preparation(**binding)
                allow = {(prepared.employer, prepared.workflow)}
                permission = Permission(prepared, Mode.AUTHORIZED_BROWSER)
                queue.check_dispatch(saved, lease, policy)
                if getattr(adapter, "requires_account", False) is True:
                    from .application_accounts import AccountReview, AccountVault, open_account
                    guard = lambda: queue.check_account(saved, lease, policy)
                    guard()
                    try:
                        open_account(adapter.account_adapter, AccountVault(queue.path.with_name("employer-accounts.sqlite3")),
                                     job["company"], (verified or {}).get("email"), guard=guard,
                                     verifier=getattr(adapter, "authorized_email_verifier", None))
                    except AccountReview as exc:
                        raise ReviewRequired("Account review: " + str(exc)) from exc
                    queue.check_dispatch(saved, lease, policy)
                run_browser_write(Mode.AUTHORIZED_BROWSER, prepared, permission=permission, allowlist=allow,
                                  external=registry, adapter=adapter)
                queue.check_dispatch(saved, lease, policy)
                attempt = reserve_live(journal, prepared, permission=permission, allowlist=allow, external=registry)
                standing_guard = None
                if application_launch_gate.LIVE_KILL_SWITCH:
                    standing_guard = lambda: queue.check_dispatch(saved, lease, policy, require_standing=True)
                receipt = dispatch_live(journal, prepared, attempt=attempt, adapter=adapter, external=registry,
                    allowlist=allow, permission=Permission(prepared, Mode.FINAL_SUBMISSION, attempt), final_enabled=True,
                    before_dispatch=lambda: queue.check_dispatch(saved, lease, policy), standing_guard=standing_guard)
                outcome, reason = "SUBMITTED", "Authoritative employer receipt verified"
    except Exception as exc:
        if attempt:
            outcome, reason = "RECONCILIATION_REQUIRED", "Submission may have occurred; verify the journal"
        elif isinstance(exc, ReviewRequired):
            outcome, reason = "NEEDS_REVIEW", str(exc)
        else:
            outcome, reason = "FAILED", "Technical failure before dispatch"
    finally:
        close = getattr(type(adapter), "close", None)
        if close is not None:
            try:
                adapter.close()
            except (OSError, RuntimeError):
                pass
    queue.finish(saved, lease, outcome, reason, receipt)
    return True
