"""Version-bound dispatch journal. Only synthetic local transport is wired."""
from contextlib import closing, contextmanager
from datetime import datetime, timezone
import json
from pathlib import Path
import sqlite3
from uuid import uuid4

from .application_launch_gate import LIVE_KILL_SWITCH


class BeforeDispatchError(Exception):
    """Transport did not start; a fresh explicitly requested attempt is safe."""


class PilotJournal:
    def __init__(self, path):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self._transaction() as db:
            db.execute("""CREATE TABLE IF NOT EXISTS pilot_attempts (
                attempt TEXT PRIMARY KEY, posting TEXT NOT NULL, version TEXT NOT NULL,
                state TEXT NOT NULL, at TEXT NOT NULL, receipt TEXT)""")
            db.execute("""CREATE UNIQUE INDEX IF NOT EXISTS pilot_active_posting
                ON pilot_attempts(posting)
                WHERE state IN ('dispatching','uncertain','confirmed')""")

    @contextmanager
    def _transaction(self):
        with closing(sqlite3.connect(self.path, timeout=15)) as db, db:
            db.row_factory = sqlite3.Row
            db.execute("BEGIN IMMEDIATE")
            yield db

    def _claim(self, posting, version):
        with self._transaction() as db:
            row = db.execute("""SELECT * FROM pilot_attempts WHERE posting=?
                               AND state IN ('dispatching','uncertain','confirmed')""", (posting,)).fetchone()
            if row:
                if row["state"] == "confirmed" and row["version"] == version:
                    return None, json.loads(row["receipt"])
                raise ValueError("Posting has a confirmed or unresolved attempt; do not dispatch again")
            token = uuid4().hex
            db.execute("INSERT INTO pilot_attempts VALUES (?,?,?,'dispatching',?,NULL)",
                       (token, posting, version, datetime.now(timezone.utc).isoformat()))
            return token, None

    def _record(self, attempt, state, receipt=None):
        with self._transaction() as db:
            result = db.execute("""UPDATE pilot_attempts SET state=?,receipt=? WHERE attempt=?
                AND state IN ('dispatching','uncertain')""",
                (state, json.dumps(receipt) if receipt else None, attempt))
            if result.rowcount != 1:
                raise ValueError("Attempt is unknown or already resolved")

    def history(self, posting):
        with self._transaction() as db:
            return [dict(row) for row in db.execute(
                "SELECT * FROM pilot_attempts WHERE posting=? ORDER BY at", (posting,))]

    @staticmethod
    def verify_fixture(evidence, attempt, version):
        if (evidence.get("mode") != "simulation" or evidence.get("external_contact") is not False
                or evidence.get("attempt") != attempt or evidence.get("application_version") != version
                or evidence.get("confirmation") != "PILOT-SIM-" + version
                or not all(evidence.get(key) is True for key in
                           ("required_validation", "conditional_location", "synthetic_attachment"))):
            raise ValueError("Receipt does not confirm the exact synthetic attempt")
        return evidence

    def reconcile_fixture(self, posting, evidence):
        row = next((row for row in self.history(posting) if row["attempt"] == evidence.get("attempt")), None)
        if not row or row["state"] not in {"dispatching", "uncertain"}:
            raise ValueError("No matching unresolved attempt")
        receipt = self.verify_fixture(evidence, row["attempt"], row["version"])
        self._record(row["attempt"], "confirmed", receipt)
        return receipt

    def dispatch(self, *, mode, posting, version, transport):
        if mode != "fixture":
            if LIVE_KILL_SWITCH:
                raise ValueError("Live dispatch is disabled")
            raise ValueError("No authorized live submission transport is installed")
        attempt, previous = self._claim(posting, version)
        if previous:
            return previous
        try:
            receipt = self.verify_fixture(transport(attempt), attempt, version)
        except BeforeDispatchError:
            self._record(attempt, "failed_before_dispatch")
            raise
        except Exception:
            self._record(attempt, "uncertain")
            raise ValueError("Outcome uncertain. Reconcile this attempt; do not resend automatically.") from None
        self._record(attempt, "confirmed", receipt)
        return receipt
