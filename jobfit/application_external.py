"""Durable external application evidence and cross-ledger duplicate protection."""
from contextlib import closing
from datetime import datetime, timezone
import hashlib
import json
from pathlib import Path
import sqlite3

from .application_ats import posting_key


def utcnow():
    return datetime.now(timezone.utc).isoformat()


class ExternalRegistry:
    def __init__(self, path):
        self.path = Path(path)

    def _read(self):
        return sqlite3.connect(self.path.resolve().as_uri() + "?mode=ro", uri=True, timeout=15)

    def lookup(self, key):
        if not self.path.is_file():
            return None
        with closing(self._read()) as db:
            db.row_factory = sqlite3.Row
            row = db.execute("SELECT * FROM external_submissions WHERE posting_key=?", (key,)).fetchone()
            if row is None and db.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='controlled_submission_claims'"
            ).fetchone():
                row = db.execute("""SELECT posting_key, attempt, status, updated
                    FROM controlled_submission_claims WHERE posting_key=?""", (key,)).fetchone()
            return dict(row) if row else None

    def claim_controlled(self, key, attempt):
        """Hold a posting across application ledgers before any possible dispatch."""
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with closing(sqlite3.connect(self.path, timeout=15)) as db, db:
            db.execute("BEGIN IMMEDIATE")
            db.execute("""CREATE TABLE IF NOT EXISTS external_submissions (
                posting_key TEXT PRIMARY KEY, employer TEXT NOT NULL, title TEXT NOT NULL,
                url TEXT NOT NULL, status TEXT NOT NULL, evidence TEXT NOT NULL, updated TEXT NOT NULL)""")
            db.execute("""CREATE TABLE IF NOT EXISTS controlled_submission_claims (
                posting_key TEXT PRIMARY KEY, attempt TEXT NOT NULL, status TEXT NOT NULL, updated TEXT NOT NULL)""")
            if (db.execute("SELECT 1 FROM external_submissions WHERE posting_key=?", (key,)).fetchone()
                    or db.execute("SELECT 1 FROM controlled_submission_claims WHERE posting_key=?", (key,)).fetchone()):
                raise ValueError("Posting already has a submission or reconciliation hold")
            db.execute("INSERT INTO controlled_submission_claims VALUES (?,?,'RECONCILIATION_REQUIRED',?)",
                       (key, attempt, utcnow()))

    def confirm_controlled(self, key, attempt):
        """Promote an already verified journal receipt without removing the duplicate hold."""
        with closing(sqlite3.connect(self.path, timeout=15)) as db, db:
            result = db.execute("""UPDATE controlled_submission_claims
                SET status='CONTROLLED_SUBMITTED',updated=? WHERE posting_key=? AND attempt=?""",
                (utcnow(), key, attempt))
            if result.rowcount != 1:
                raise ValueError("No matching global submission claim")

    def entries(self):
        if not self.path.is_file():
            return []
        with closing(self._read()) as db:
            db.row_factory = sqlite3.Row
            return [dict(row) for row in db.execute("SELECT * FROM external_submissions ORDER BY updated DESC")]

    def source_ledgers(self):
        if not self.path.is_file():
            return []
        with closing(self._read()) as db:
            if not db.execute("SELECT 1 FROM sqlite_master WHERE name='external_source_ledgers'").fetchone():
                return []
            return [Path(row[0]) for row in db.execute("SELECT DISTINCT path FROM external_source_ledgers")]

    def register_source(self, key, path):
        with closing(sqlite3.connect(self.path, timeout=15)) as db, db:
            db.execute("BEGIN IMMEDIATE")
            db.execute("""CREATE TABLE IF NOT EXISTS external_source_ledgers (
                posting_key TEXT PRIMARY KEY, path TEXT NOT NULL)""")
            db.execute("INSERT OR IGNORE INTO external_source_ledgers VALUES (?,?)",
                       (key, str(Path(path).resolve())))

    def _save(self, key, employer, title, url, status, evidence):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with closing(sqlite3.connect(self.path, timeout=15)) as db, db:
            db.execute("BEGIN IMMEDIATE")
            db.execute("""CREATE TABLE IF NOT EXISTS external_submissions (
                posting_key TEXT PRIMARY KEY, employer TEXT NOT NULL, title TEXT NOT NULL,
                url TEXT NOT NULL, status TEXT NOT NULL, evidence TEXT NOT NULL, updated TEXT NOT NULL)""")
            row = db.execute("SELECT status,evidence FROM external_submissions WHERE posting_key=?", (key,)).fetchone()
            if row and row[0] == "EXTERNALLY_SUBMITTED":
                if status == row[0] and json.loads(row[1]) != evidence:
                    raise ValueError("A different confirmation already exists; reconcile manually")
                return
            db.execute("""INSERT INTO external_submissions VALUES (?,?,?,?,?,?,?)
                ON CONFLICT(posting_key) DO UPDATE SET status=excluded.status,
                evidence=excluded.evidence, updated=excluded.updated""",
                (key, employer, title, url, status, json.dumps(evidence, ensure_ascii=False), utcnow()))

    def hold(self, job, *, artifact=None):
        evidence = {"source": "ChatGPT Work", "verification": "pending"}
        if artifact:
            with Path(artifact).open("rb") as source:
                data = source.read(2_000_001)
            if len(data) > 2_000_000:
                raise ValueError("Evidence file exceeds the local import limit")
            evidence["artifact_sha256"] = hashlib.sha256(data).hexdigest()
        self._save(posting_key(job["url"]), job["company"], job["title"], job["url"],
                   "RECONCILIATION_REQUIRED", evidence)

    @staticmethod
    def observed_evidence(record):
        """Validate the original locally recorded browser confirmation."""
        key = record["posting_key"]
        receipt = json.loads(record.get("receipt") or "{}")
        if receipt.get("submission_source") == "ChatGPT Work":
            observed = receipt.copy()
            observed.pop("submission_source", None)
            observed.pop("application_status", None)
            receipt = observed
        url = record["url"]
        official = url.split("?", 1)[0].rstrip("/") + "/confirmation"
        recorded = any(event["state"] == "submitted" and
                       event["note"] == "User-authorized hosted submission confirmed by Greenhouse"
                       for event in record["events"])
        if (record["state"] != "submitted" or posting_key(url) != key or not key.startswith("greenhouse:")
                or not recorded or receipt.get("mode") != "live"
                or receipt.get("workflow") != "official Greenhouse hosted form"
                or receipt.get("confirmation") != "Thank you for your application."
                or receipt.get("confirmation_url") != official or not record.get("submitted_at")):
            raise ValueError("No trusted local Greenhouse confirmation; use the reconciliation hold")
        timestamp = datetime.fromisoformat(record["submitted_at"])
        if timestamp.tzinfo is None:
            raise ValueError("Original submission timestamp must include a timezone")
        return {**receipt, "source": "ChatGPT Work", "verification": "official hosted confirmation observed",
                "submitted_at": record["submitted_at"], "posting_key": key}

    def confirm_observed(self, record):
        evidence = self.observed_evidence(record)
        self._save(record["posting_key"], record["employer"], record["title"], record["url"],
                   "EXTERNALLY_SUBMITTED", evidence)
        return evidence
