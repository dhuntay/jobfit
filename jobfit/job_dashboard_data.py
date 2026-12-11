"""Read existing JobFit databases and store manual tracking separately."""
from contextlib import closing, contextmanager
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
import json
import os
import re
from pathlib import Path
import sqlite3
from urllib.parse import parse_qsl, urlencode, urlsplit
from uuid import UUID
import webbrowser

from .application_agent import ApplicationLedger
from .application_ats import posting_key
from .application_external import ExternalRegistry
from .discovery import AGGREGATOR_NAMES, VALID_PROVIDERS, Decision
from .eligibility import find_review_flags
from .employer_exclusions import employer_excluded

STATUSES = ("To Apply", "Applied", "Needs Follow-up", "Skipped")
VIEWS = (*STATUSES, "All Jobs")
TRACKER_ID = 0x4A465431
RESUME_EXTENSIONS = {".docx", ".pdf"}
HELD = {"RECONCILIATION_REQUIRED", "CONTROLLED_SUBMITTED", "EXTERNALLY_SUBMITTED"}


def read_rows(path, query, params=()):
    uri = Path(path).resolve().as_uri() + "?mode=ro"
    with closing(sqlite3.connect(uri, uri=True, timeout=2)) as db:
        db.row_factory = sqlite3.Row
        return [dict(row) for row in db.execute(query, params)]


def decode(value):
    result = json.loads(value or "{}")
    return result if isinstance(result, dict) else {}


def timestamp(value):
    try:
        result = datetime.fromisoformat(value)
        return result if result.tzinfo else result.replace(tzinfo=timezone.utc)
    except (ValueError, TypeError):
        return datetime.min.replace(tzinfo=timezone.utc)


def identity(url):
    try:
        parsed = urlsplit(url)
        if (parsed.scheme == "https" and parsed.hostname and parsed.username is None and parsed.password is None
                and not any(c.isspace() or ord(c) < 32 or c == chr(92) for c in url)):
            return posting_key(url)
    except ValueError:
        pass
    return ""


def host_matches(host, domain):
    return host == domain or host.endswith("." + domain)


PORTALS = {
    "weworkremotely.com": "We Work Remotely",
    "remoteok.com": "Remote OK",
    "linkedin.com": "LinkedIn",
    "indeed.com": "Indeed",
    "dice.com": "Dice",
    "glassdoor.com": "Glassdoor",
    "talenthop.com": "TalentHop",
    "remotehunter.com": "Remote Hunter",
}
ATS_LABELS = {"greenhouse": "Greenhouse", "lever": "Lever", "lever-eu": "Lever", "ashby": "Ashby"}


def source_identity(url):
    key = identity(url)
    if not key or not key.startswith("unsupported:"):
        return key
    parsed = urlsplit(url)
    query = dict(parse_qsl(parsed.query))
    if host_matches(parsed.hostname, "linkedin.com"):
        match = re.search(r"/jobs/view/(?:[^/]+-)?([0-9]+)/?$", parsed.path)
        job_id = match[1] if match else query.get("currentJobId", "")
        if job_id.isascii() and job_id.isdecimal():
            return "linkedin:" + job_id
    if host_matches(parsed.hostname, "indeed.com"):
        job_id = query.get("jk") or query.get("vjk", "")
        if re.fullmatch(r"[a-zA-Z0-9]+", job_id):
            return "indeed:" + job_id
    if host_matches(parsed.hostname, "dice.com"):
        match = re.search(r"/job-detail/([a-fA-F0-9-]{36})/?$", parsed.path)
        if match:
            return "dice:" + match[1].lower()
    meaningful = sorted((name, value) for name, value in parse_qsl(parsed.query, keep_blank_values=True)
                        if not name.startswith("utm_") and name not in {"source", "ref", "refId", "trackingId"})
    return key + ("?" + urlencode(meaningful) if meaningful else "")


def official_url(url, provider=""):
    key = identity(url)
    if not key:
        return ""
    host = urlsplit(url).hostname
    if any(host_matches(host, name) for name in PORTALS):
        return ""
    if (provider in VALID_PROVIDERS - AGGREGATOR_NAMES.keys() or not key.startswith("unsupported:")
            or any(host_matches(host, name) for name in
                   ("myworkdayjobs.com", "ats.rippling.com", "applicantpro.com"))):
        return url
    return ""

@dataclass
class History:
    label: str
    date: str = ""
    receipt: dict = field(default_factory=dict)
    confirmed: bool = False
    duplicate_hold: bool = False
    follow_up: bool = False
    ledger: Path | None = None
    record_id: int | None = None
    prepared: bool = False
    reason: str = ""


@dataclass
class Opportunity:
    key: str
    employer: str
    title: str
    location: str
    url: str = ""
    apply_url: str = ""
    discovered: str = ""
    score: int | None = None
    screening: str = ""
    reason: str = ""
    description: str = ""
    history: list[History] = field(default_factory=list)
    tracking: dict = field(default_factory=dict)
    excluded: bool = False
    provider: str = ""
    resume_path: str = ""

    @property
    def listing_url(self):
        return self.tracking.get("source_url") or self.url

    @property
    def source(self):
        url = self.listing_url
        key = identity(url)
        if key:
            host = urlsplit(url).hostname
            for domain, label in PORTALS.items():
                if host_matches(host, domain):
                    return label
            return ATS_LABELS.get(key.partition(":")[0]) or ATS_LABELS.get(self.provider) or host.removeprefix("www.")
        return ATS_LABELS.get(self.provider) or AGGREGATOR_NAMES.get(self.provider, "")

    @property
    def listing_timestamp(self):
        return self.tracking.get("feed_timestamp") or self.discovered

    @property
    def status(self):
        if self.tracking and (self.tracking["status"] != "To Apply"
                              or not any(item.duplicate_hold for item in self.history)):
            return self.tracking["status"]
        if any(item.follow_up and item.confirmed for item in self.history):
            return "Needs Follow-up"
        if any(item.confirmed for item in self.history):
            return "Applied"
        if any(item.follow_up for item in self.history):
            return "Needs Follow-up"
        return "To Apply"

    @property
    def applied_at(self):
        dates = [item.date for item in self.history if item.confirmed and item.date]
        if self.tracking.get("applied_at"):
            dates.append(self.tracking["applied_at"])
        return min(dates, key=timestamp, default="")

    @property
    def apply_block(self):
        if self.excluded or employer_excluded(self.employer):
            return "Employer excluded."
        if self.applied_at or self.status == "Applied" or any(item.duplicate_hold for item in self.history):
            return "Application already recorded or awaiting reconciliation."
        if self.screening == "skip":
            return "Excluded by discovery screening."
        if self.status == "Skipped":
            return "Change the status to review this skipped job."
        if not self.apply_url:
            return "Official employer link unavailable."
        return ""

    def eligibility(self):
        return find_review_flags(self.description, title=self.title) if self.description else []


@dataclass(frozen=True)
class FeedAssessment:
    timestamp: str
    description: str
    decision: Decision


class Tracking:
    def __init__(self, path):
        self.path = Path(path)

    def _connect(self, mode):
        return sqlite3.connect(self.path.resolve().as_uri() + "?mode=" + mode, uri=True, timeout=2)

    @staticmethod
    def _validate(db):
        if db.execute("PRAGMA application_id").fetchone()[0] != TRACKER_ID:
            raise ValueError("The tracking path belongs to another database.")

    def read(self):
        if not self.path.exists():
            return {}
        with closing(self._connect("ro")) as db:
            self._validate(db)
            db.row_factory = sqlite3.Row
            rows = {row["posting"]: dict(row) for row in db.execute("SELECT * FROM manual_jobs")}
            if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='manual_job_links'").fetchone():
                for link in db.execute("SELECT posting, source_key, source_url, employer_key, employer_url FROM manual_job_links"):
                    if link["posting"] in rows:
                        rows[link["posting"]].update(dict(link))
            if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='manual_feed_assessments'").fetchone():
                for assessment in db.execute("SELECT * FROM manual_feed_assessments"):
                    if assessment["posting"] in rows:
                        rows[assessment["posting"]].update(dict(assessment))
            return rows

    def events(self, key):
        if not self.path.exists():
            return []
        with closing(self._connect("ro")) as db:
            self._validate(db)
            db.row_factory = sqlite3.Row
            return [dict(row) for row in db.execute(
                "SELECT status, notes, changed_at FROM manual_events WHERE posting=? ORDER BY id DESC", (key,))]

    def resume_links(self):
        if not self.path.exists():
            return {}
        with closing(self._connect("ro")) as db:
            self._validate(db)
            if not db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='manual_resume_links'").fetchone():
                return {}
            return dict(db.execute("SELECT posting, path FROM manual_resume_links"))

    def set_resume(self, key, relative_path):
        with self._write() as db:
            db.execute("CREATE TABLE IF NOT EXISTS manual_resume_links (posting TEXT PRIMARY KEY, path TEXT NOT NULL)")
            db.execute("""INSERT INTO manual_resume_links VALUES (?,?)
                ON CONFLICT(posting) DO UPDATE SET path=excluded.path""", (key, relative_path))

    @staticmethod
    def _save_feed_assessment(db, key, assessment, *, refresh_score=False):
        db.execute("""CREATE TABLE IF NOT EXISTS manual_feed_assessments (
            posting TEXT PRIMARY KEY, feed_timestamp TEXT NOT NULL, feed_description TEXT NOT NULL,
            feed_score INTEGER NOT NULL, feed_screening TEXT NOT NULL, feed_reason TEXT NOT NULL)""")
        db.execute("""INSERT INTO manual_feed_assessments VALUES (?,?,?,?,?,?)
            ON CONFLICT(posting) DO UPDATE SET feed_timestamp=excluded.feed_timestamp,
            feed_description=excluded.feed_description, feed_score=excluded.feed_score,
            feed_screening=excluded.feed_screening, feed_reason=excluded.feed_reason
            WHERE excluded.feed_timestamp > manual_feed_assessments.feed_timestamp
               OR (? AND excluded.feed_timestamp = manual_feed_assessments.feed_timestamp
                   AND excluded.feed_description = manual_feed_assessments.feed_description
                   AND (excluded.feed_score != manual_feed_assessments.feed_score
                        OR excluded.feed_screening != manual_feed_assessments.feed_screening
                        OR excluded.feed_reason != manual_feed_assessments.feed_reason))""",
                   (key, assessment.timestamp, assessment.description, assessment.decision.score,
                    assessment.decision.status, assessment.decision.reason, refresh_score))

    def update_feed_assessment(self, key, assessment, *, refresh_score=False):
        with closing(self._connect("rw")) as db, db:
            db.execute("BEGIN IMMEDIATE")
            self._validate(db)
            if db.execute("SELECT 1 FROM manual_jobs WHERE posting=?", (key,)).fetchone():
                self._save_feed_assessment(db, key, assessment, refresh_score=refresh_score)

    @contextmanager
    def _write(self):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        existed = self.path.exists()
        if existed:
            with closing(self._connect("ro")) as db:
                self._validate(db)
        with closing(self._connect("rw" if existed else "rwc")) as db, db:
            db.execute("BEGIN IMMEDIATE")
            version = db.execute("PRAGMA application_id").fetchone()[0]
            if not existed and version == 0 and not db.execute("SELECT 1 FROM sqlite_master").fetchone():
                db.execute(f"PRAGMA application_id={TRACKER_ID}")
                db.execute("""CREATE TABLE manual_jobs (
                    posting TEXT PRIMARY KEY, employer TEXT, title TEXT, location TEXT, url TEXT,
                    discovered TEXT, score INTEGER, status TEXT, notes TEXT, changed_at TEXT, applied_at TEXT)""")
                db.execute("""CREATE TABLE manual_events (
                    id INTEGER PRIMARY KEY, posting TEXT, status TEXT, notes TEXT, changed_at TEXT)""")
                db.execute("CREATE INDEX manual_events_posting ON manual_events(posting)")
            self._validate(db)
            yield db

    def save(self, job, status, notes, *, links=None, feed_assessment=None):
        if status not in STATUSES:
            raise ValueError("Choose a job status.")
        if status == "To Apply" and any(item.duplicate_hold for item in job.history):
            raise ValueError("This posting has an existing submission or reconciliation hold.")
        with self._write() as db:
            self._save(db, job, status, notes, datetime.now(timezone.utc).isoformat(),
                       links=links, feed_assessment=feed_assessment)

    def mark_applied(self, jobs):
        pending = {job.key: job for job in jobs if job.status != "Applied"}
        if not pending:
            return 0
        with self._write() as db:
            now = datetime.now(timezone.utc).isoformat()
            for job in pending.values():
                self._save(db, job, "Applied", job.tracking.get("notes", ""), now)
        return len(pending)

    def _save(self, db, job, status, notes, now, *, links=None, feed_assessment=None):
        current = db.execute("SELECT status, notes, applied_at, changed_at FROM manual_jobs WHERE posting=?",
                             (job.key,)).fetchone()
        expected = tuple(job.tracking[name] for name in ("status", "notes", "applied_at", "changed_at")) if job.tracking else None
        if current != expected:
            raise ValueError("This job changed in another window. Reopen the status editor.")
        if links:
            db.execute("""CREATE TABLE IF NOT EXISTS manual_job_links (
                posting TEXT PRIMARY KEY, source_key TEXT NOT NULL UNIQUE, source_url TEXT NOT NULL,
                employer_key TEXT UNIQUE, employer_url TEXT NOT NULL)""")
            saved_links = db.execute(
                "SELECT source_key, source_url, employer_key, employer_url FROM manual_job_links WHERE posting=?",
                (job.key,)).fetchone()
            expected_links = (tuple(job.tracking[field] for field in (
                "source_key", "source_url", "employer_key", "employer_url"))
                if job.tracking.get("source_url") else None)
            if saved_links != expected_links:
                raise ValueError("The job links changed in another window. Refresh and try again.")
            db.execute("""INSERT INTO manual_job_links VALUES (?,?,?,?,?)
                ON CONFLICT(posting) DO UPDATE SET source_key=excluded.source_key, source_url=excluded.source_url,
                employer_key=excluded.employer_key, employer_url=excluded.employer_url""", (job.key, *links))
        if feed_assessment is not None:
            self._save_feed_assessment(db, job.key, feed_assessment)
        notes = notes.strip()
        if current and current[:2] == (status, notes):
            return
        applied = current[2] if current else ""
        if status == "Applied" and not (applied or job.applied_at):
            applied = now
        elif status == "To Apply":
            applied = ""
        db.execute("""INSERT INTO manual_jobs VALUES (?,?,?,?,?,?,?,?,?,?,?)
            ON CONFLICT(posting) DO UPDATE SET status=excluded.status, notes=excluded.notes,
                changed_at=excluded.changed_at, applied_at=excluded.applied_at""",
                   (job.key, job.employer, job.title, job.location, job.url, job.discovered,
                    job.score, status, notes, now, applied))
        db.execute("INSERT INTO manual_events(posting,status,notes,changed_at) VALUES (?,?,?,?)",
                   (job.key, status, notes, now))


def ledger_history(ledger, row):
    receipt = decode(row["receipt"])
    confirmed = False
    if row["state"] == "submitted" and receipt.get("mode") == "live":
        try:
            ExternalRegistry.observed_evidence(ledger.view(row["id"]))
            confirmed = True
        except ValueError:
            pass
    simulated = receipt.get("mode") == "simulation"
    uncertain = row["state"] in {"submitted", "submitting"} and not (confirmed or simulated)
    label = row["state"].replace("_", " ").capitalize()
    if row["state"] == "submitted":
        label = ("Employer confirmation" if confirmed else "Offline simulation" if simulated
                 else "Legacy submission awaiting verification")
    return History(label, row["submitted_at"] if confirmed else row["updated_at"], receipt, confirmed,
                   confirmed or uncertain, uncertain or (confirmed and row.get("follow_up") == "planned"),
                   ledger.path, row["id"], bool(row["has_preview"]))


def greenhouse_confirmation(key, url):
    return (isinstance(url, str) and url.endswith("/confirmation") and key.startswith("greenhouse:")
            and identity(url.removesuffix("/confirmation")) == key)


def controlled_receipt(key, receipt):
    # These are the receipt fields retained by the dispatch-time verifier.
    if (receipt.get("mode") != "live" or receipt.get("posting") != key or not receipt.get("attempt")
            or not re.fullmatch(r"[0-9a-f]{64}", str(receipt.get("evidence_reference", "")))):
        return False
    if key.startswith(("lever:", "lever-eu:")):
        identifier = str(receipt.get("application_id", ""))
        try:
            return str(UUID(identifier)) == identifier
        except ValueError:
            return False
    return (receipt.get("confirmation_text") == "Thank you for your application."
            and greenhouse_confirmation(key, receipt.get("confirmation_url")))

class DashboardData:
    def __init__(self, discovery, ledger, archives=(), *, resume_folder=None):
        self.discovery = Path(discovery)
        self.ledger = ledger
        self.archives = tuple(Path(path) for path in archives)
        self.folder = ledger.path.parent
        self.tracking = Tracking(self.folder / "manual-job-tracking.sqlite3")
        self.resume_folder = Path(resume_folder or "resume").resolve()

    def _resume_file(self, path):
        path = (self.resume_folder / path).resolve()
        if not path.is_relative_to(self.resume_folder) or path.suffix.lower() not in RESUME_EXTENSIONS:
            raise ValueError(f"Choose a Word (.docx) or PDF file inside {self.resume_folder}.")
        if not path.is_file():
            raise ValueError(f"Resume file is missing. Link it again from the Resume column.\n{path}")
        return path

    def link_resume(self, key, path):
        resume = self._resume_file(path)
        jobs, _, history_ok = self.load()
        if not history_ok or key not in jobs:
            raise ValueError("The job or its tracking data is unavailable. Refresh and try again.")
        self.tracking.set_resume(key, resume.relative_to(self.resume_folder).as_posix())

    def open_resume(self, job):
        resume = self._resume_file(job.resume_path)
        self._open_resume_path(resume)

    def open_resume_directory(self, job):
        self._open_resume_path(self._resume_file(job.resume_path).parent)

    @staticmethod
    def _open_resume_path(path):
        if os.name == "nt":
            os.startfile(str(path))
        elif not webbrowser.open(path.as_uri()):
            raise OSError("Could not open the resume location.")

    def blocked_employers(self):
        if self.ledger.path.is_file():
            return self.ledger.setting("policy").get("blocked_employers", ())
        return ()

    def load(self):
        jobs, errors = {}, []
        history_ok = True

        def read(path, query, *, optional=False, history=True):
            nonlocal history_ok
            if optional and not path.exists():
                return []
            try:
                return read_rows(path, query)
            except (OSError, sqlite3.Error):
                errors.append(f"Could not read {path.name}.")
                if history:
                    history_ok = False
                return []

        def add(key, employer, title, location="", url=""):
            if key not in jobs:
                jobs[key] = Opportunity(key, employer, title, location, url, official_url(url))
            return jobs[key]

        blocked_employers = ()
        try:
            blocked_employers = self.blocked_employers()
        except (OSError, ValueError, sqlite3.Error):
            errors.append("Could not read the existing employer exclusion policy.")
            history_ok = False
        discoveries = read(self.discovery, """SELECT provider, board, source_job_id, company, title, location,
            url, first_seen_utc, status, score, reason,
            CASE WHEN status IN ('shortlist','review_location') THEN description ELSE '' END AS description
            FROM discoveries ORDER BY score DESC, first_seen_utc DESC, id DESC""",
                           optional=True, history=False)
        lookup = {}
        for row in discoveries:
            provider = row["provider"]
            key = identity(row["url"]) or json.dumps([provider, row["board"], row["source_job_id"]])
            lookup.setdefault(key, row)
            if (row["status"] not in {"shortlist", "review_location"}
                    or employer_excluded(row["company"], blocked_employers)):
                continue
            current = jobs.get(key)
            direct = official_url(row["url"], provider) if provider not in AGGREGATOR_NAMES else ""
            if current:
                if direct and not current.apply_url:
                    current.url, current.apply_url = row["url"], direct
                    current.provider = provider
                continue
            jobs[key] = Opportunity(key, row["company"], row["title"], row["location"], row["url"],
                                    direct, row["first_seen_utc"], row["score"], row["status"],
                                    row["reason"], row["description"], provider=provider)

        registry = self.ledger.external
        paths = [self.ledger.path, *self.archives]
        if registry:
            try:
                paths.extend(registry.source_ledgers())
            except (OSError, sqlite3.Error):
                errors.append("Could not read the external ledger index.")
                history_ok = False
        for path in dict.fromkeys(path.resolve() for path in paths):
            ledger = ApplicationLedger(path, read_only=True)
            columns = {row["name"] for row in read(path, "PRAGMA table_info(application_records)", optional=True)}
            if not columns:
                if path.is_file():
                    errors.append(f"Application records unavailable in {path.name}.")
                    history_ok = False
                continue
            follow_up = "follow_up" if "follow_up" in columns else "NULL AS follow_up"
            for row in read(path, "SELECT id, posting_key, employer, title, location, url, state, receipt, "
                            "updated_at, submitted_at, envelope IS NOT NULL AS has_preview, "
                            f"{follow_up} FROM application_records ORDER BY updated_at DESC, id DESC"):
                if employer_excluded(row["employer"], blocked_employers) and row["state"] not in {
                    "submitted", "submitting", "withdrawn", "rejected", "failed"
                }:
                    continue
                key = row["posting_key"]
                job = add(key, row["employer"], row["title"], row["location"], row["url"])
                try:
                    job.history.append(ledger_history(ledger, row))
                except (ValueError, sqlite3.Error, OSError):
                    errors.append(f"Could not read application evidence in {path.name}.")
                    history_ok = False

        registry_path = registry.path if registry else self.folder / "external-submissions.sqlite3"
        tables = {row["name"] for row in read(registry_path, "SELECT name FROM sqlite_master WHERE type='table'",
                                              optional=True)}
        if "external_submissions" in tables:
            for row in read(registry_path, "SELECT * FROM external_submissions"):
                key = row["posting_key"]
                job = add(key, row["employer"], row["title"], url=row["url"])
                try:
                    receipt = decode(row["evidence"])
                except ValueError:
                    receipt = {}
                confirmed = (row["status"] == "EXTERNALLY_SUBMITTED" and receipt.get("posting_key") == key
                             and receipt.get("verification") == "official hosted confirmation observed"
                             and receipt.get("mode") == "live"
                             and receipt.get("confirmation") == "Thank you for your application."
                             and receipt.get("workflow") == "official Greenhouse hosted form"
                             and greenhouse_confirmation(key, receipt.get("confirmation_url"))
                             and timestamp(receipt.get("submitted_at")).year > 1)
                label = "Employer confirmation recorded externally" if confirmed else "External submission awaiting verification"
                job.history.append(History(label, receipt.get("submitted_at") if confirmed else row["updated"],
                                           receipt, confirmed, True, not confirmed))

        queue = self.folder / "auto-apply-continuous.sqlite3"
        for row in read(queue, """SELECT * FROM opportunities
                WHERE state IN ('SUBMITTED','RECONCILIATION_REQUIRED','PROCESSING')""", optional=True):
            key = row["posting"]
            job = add(key, row["employer"], row["title"], row["location"], row["url"])
            try:
                receipt = decode(row["receipt"])
            except ValueError:
                receipt = {}
            confirmed = row["state"] == "SUBMITTED" and controlled_receipt(key, receipt)
            simulated = receipt.get("mode") == "simulation"
            label = ("Employer confirmation (prior queue)" if confirmed else "Offline simulation (prior queue)"
                     if simulated else "Prior queue attempt awaiting review")
            job.history.append(History(label, row["updated"], receipt, confirmed,
                                       not simulated, not (simulated or confirmed), reason=row["reason"]))

        journal = self.folder / "controlled-browser.sqlite3"
        for row in read(journal, "SELECT * FROM controlled_attempts WHERE namespace='live' "
                        "AND state IN ('reserved','dispatching','uncertain','confirmed')", optional=True):
            key = row["posting"]
            if key not in jobs and key in lookup:
                found = lookup[key]
                add(key, found["company"], found["title"], found["location"], found["url"])
            job = add(key, "", key)
            try:
                receipt = decode(row["receipt"])
            except ValueError:
                receipt = {}
            confirmed = (row["state"] == "confirmed" and row["token"] == receipt.get("attempt")
                         and controlled_receipt(key, receipt))
            job.history.append(History("Employer confirmation (attempt journal)" if confirmed else "Prior attempt awaiting review",
                                       row["updated"], receipt, confirmed, True, not confirmed))
        if "controlled_submission_claims" in tables:
            for row in read(registry_path, "SELECT posting_key, status, updated FROM controlled_submission_claims"):
                key = row["posting_key"]
                if row["status"] not in HELD:
                    continue
                found = lookup.get(key)
                if found:
                    add(key, found["company"], found["title"], found["location"], found["url"])
                job = add(key, "", key)
                if not any(item.duplicate_hold for item in job.history):
                    job.history.append(History("Prior submission claim awaiting review", row["updated"],
                                               duplicate_hold=True, follow_up=True))
        try:
            for key, row in self.tracking.read().items():
                add(key, row["employer"], row["title"], row["location"], row["url"]).tracking = row
            for key, path in self.tracking.resume_links().items():
                if key in jobs:
                    jobs[key].resume_path = path
        except (ValueError, OSError, sqlite3.Error):
            errors.append("Could not read manual job tracking.")
            history_ok = False

        for key, job in jobs.items():
            job.excluded = employer_excluded(job.employer, blocked_employers)
            row = lookup.get(key)
            if row and job.score is None:
                job.provider = row["provider"]
                job.discovered, job.score = row["first_seen_utc"], row["score"]
                job.screening, job.reason, job.description = row["status"], row["reason"], row["description"]
                job.apply_url = official_url(row["url"], row["provider"]) if row["provider"] not in AGGREGATOR_NAMES else ""
            if not row and job.tracking:
                job.discovered, job.score = job.tracking["discovered"], job.tracking["score"]
                if "feed_score" in job.tracking:
                    job.score = job.tracking["feed_score"]
                    if job.tracking["feed_screening"] != "skip":
                        job.screening = job.tracking["feed_screening"]
                    job.reason = job.tracking["feed_reason"]
                    job.description = job.tracking["feed_description"]
        # A manually linked source and its original posting share one row. A later
        # discovery can add screening information without hiding any tracked record.
        aliases = {}
        for job in jobs.values():
            for url in (job.url, job.apply_url):
                key = source_identity(url)
                if key:
                    aliases.setdefault(key, set()).add(job.key)
        for job in list(jobs.values()):
            if not job.tracking.get("source_url"):
                continue
            match_keys = aliases.get(job.tracking["source_key"], set()) | aliases.get(
                job.tracking["employer_key"], set())
            for match_key in sorted(match_keys - {job.key}):
                other = jobs.get(match_key)
                if not other or other.tracking:
                    continue
                job.history.extend(other.history)
                job.excluded = job.excluded or other.excluded
                job.resume_path = job.resume_path or other.resume_path
                if other.apply_url and other.score is not None:
                    job.score, job.screening, job.reason, job.description = (
                        other.score, other.screening, other.reason, other.description)
                del jobs[match_key]
            job.apply_url = job.tracking["employer_url"] or job.apply_url
        return jobs, list(dict.fromkeys(errors)), history_ok

    def add_manual(self, *, employer, title, location, source_url, employer_url, status, notes,
                   skip_existing=False, discovered="", feed_assessment=None, refresh_feed_score=False):
        employer, title, location = (value.strip() for value in (employer, title, location))
        source_url, employer_url = source_url.strip(), employer_url.strip()
        if not employer or not title:
            raise ValueError("Enter the employer and job title.")
        source_key = source_identity(source_url)
        if not source_key or (urlsplit(source_url).path in ("", "/") and not urlsplit(source_url).query):
            raise ValueError("Paste the HTTPS link to the individual job posting.")
        employer_url = employer_url or official_url(source_url)
        employer_key = source_identity(employer_url)
        if employer_url and (not employer_key
                             or (urlsplit(employer_url).path in ("", "/") and not urlsplit(employer_url).query)
                             or any(host_matches(urlsplit(employer_url).hostname, domain) for domain in PORTALS)):
            raise ValueError("Use the original employer or applicant tracking system link, or leave it blank.")
        jobs, _, history_ok = self.load()
        if not history_ok:
            raise ValueError("Application history could not be checked. Refresh and try again.")
        if employer_excluded(employer, self.blocked_employers()):
            raise ValueError("Employer excluded.")
        wanted = {source_key, employer_key} - {""}
        matches = [job for job in jobs.values() if wanted.intersection({
            job.key, source_identity(job.listing_url), source_identity(job.apply_url),
        })]
        if skip_existing and matches:
            if len(matches) == 1 and matches[0].tracking and feed_assessment is not None:
                tracked = matches[0]
                previous = tracked.tracking.get("feed_timestamp")
                if (previous is None or feed_assessment.timestamp > previous
                        or (refresh_feed_score and feed_assessment.timestamp == previous)):
                    self.tracking.update_feed_assessment(tracked.key, feed_assessment, refresh_score=refresh_feed_score)
            return None
        tracked = [job for job in matches if job.tracking]
        if len(tracked) > 1:
            raise ValueError("Both links already belong to tracked jobs. Review the existing records.")
        if matches:
            job = tracked[0] if tracked else next(
                (item for item in matches if source_identity(item.listing_url) == source_key), matches[0])
            if any(item.excluded for item in matches):
                raise ValueError("Employer excluded.")
            if tracked and (not employer_url or job.apply_url):
                raise ValueError("This job is already in JobFit. Use Update status / notes on its existing row.")
            if job.tracking:
                # A link can be attached to a previously tracked posting without changing its status.
                status, notes = job.status, job.tracking["notes"]
                source_url = job.tracking.get("source_url") or source_url
                source_key = source_identity(source_url)
            elif any(item.applied_at or any(record.duplicate_hold for record in item.history) for item in matches):
                raise ValueError("This job already has a submission or a reconciliation hold. Review its history.")
            employer_url = employer_url or job.apply_url
            employer_key = source_identity(employer_url)
        else:
            job = Opportunity(employer_key or source_key, employer, title, location, source_url,
                              discovered=discovered or datetime.now(timezone.utc).isoformat())
        try:
            self.tracking.save(job, status, notes,
                               links=(source_key, source_url, employer_key or None, employer_url),
                               feed_assessment=feed_assessment)
        except sqlite3.IntegrityError as exc:
            raise ValueError("One of these links is already attached to a job. Refresh and review the existing row.") from exc
        return job.key

    def open_listing(self, key):
        jobs, _, _ = self.load()
        job = jobs.get(key)
        if not job or not identity(job.listing_url):
            raise ValueError("No listing link is available.")
        if not webbrowser.open(job.listing_url, new=2):
            raise OSError("Your default browser could not be opened.")

    def open_application(self, key):
        jobs, _, history_ok = self.load()
        job = jobs.get(key)
        if not history_ok or job is None:
            raise ValueError("Application history could not be checked. Refresh and try again.")
        if job.apply_block:
            raise ValueError(job.apply_block)
        if not webbrowser.open(job.apply_url, new=2):
            raise OSError("Your default browser could not be opened.")


def visible_jobs(jobs, view, search, screening, sort, *, maximum_age_days=None):
    cutoff = (datetime.now(timezone.utc) - timedelta(days=maximum_age_days)
              if view == "To Apply" and maximum_age_days is not None else None)
    terms = search.casefold().split()
    result = [job for job in jobs if (view == "All Jobs" or job.status == view)
              and (screening == "Any screening result" or job.screening == screening)
              and (cutoff is None or job.tracking or job.history or not job.discovered
                   or timestamp(job.discovered) >= cutoff)
              and all(term in f"{job.employer} {job.title} {job.location}".casefold() for term in terms)]
    if sort == "Employer A–Z":
        return sorted(result, key=lambda job: (job.employer.casefold(), job.title.casefold()))
    if sort == "Newest first":
        return sorted(result, key=lambda job: timestamp(job.listing_timestamp), reverse=True)
    return sorted(result, key=lambda job: (-1 if job.score is None else job.score,
                                           timestamp(job.listing_timestamp)), reverse=True)
