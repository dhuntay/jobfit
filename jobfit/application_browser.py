"""Durable offline browser acceptance runner. It has no live submission transport."""
import argparse
from contextlib import closing, contextmanager
from datetime import datetime, timedelta, timezone
import hashlib
import json
import os
from pathlib import Path
import re
import sqlite3
import subprocess
from uuid import uuid4


SCRIPT = Path(__file__).resolve().parent.parent / "scripts/jobfit-browser-dry-run.cjs"


def _now():
    return datetime.now(timezone.utc)


class BrowserJournal:
    def __init__(self, directory):
        self.directory = Path(directory).resolve()
        self.directory.mkdir(parents=True, exist_ok=True)
        self.path = self.directory / "browser-journal.sqlite3"
        with self.transaction() as db:
            db.execute("""CREATE TABLE IF NOT EXISTS offline_attempts (
                key TEXT PRIMARY KEY, attempt TEXT NOT NULL, version TEXT NOT NULL,
                state TEXT NOT NULL, updated TEXT NOT NULL, receipt TEXT
            )""")

    @contextmanager
    def transaction(self):
        with closing(sqlite3.connect(self.path, timeout=10)) as db, db:
            db.row_factory = sqlite3.Row
            db.execute("BEGIN IMMEDIATE")
            yield db

    def show(self, key):
        with self.transaction() as db:
            row = db.execute("SELECT * FROM offline_attempts WHERE key=?", (key,)).fetchone()
            return dict(row) if row else None

    def claim(self, key, version):
        with self.transaction() as db:
            row = db.execute("SELECT * FROM offline_attempts WHERE key=?", (key,)).fetchone()
            if row:
                if row["version"] != version:
                    raise ValueError("Fixture version changed; use a new offline acceptance key")
                if row["state"] == "confirmed":
                    return None, json.loads(row["receipt"])
                if row["state"] != "retryable":
                    raise ValueError("Existing attempt requires reconciliation; automatic retry is disabled")
            count = db.execute("SELECT count(*) FROM offline_attempts WHERE updated >= ?",
                               ((_now() - timedelta(days=1)).isoformat(),)).fetchone()[0]
            if not row and count >= 5:
                raise ValueError("Offline browser acceptance rate limit reached")
            attempt = uuid4().hex
            db.execute("""INSERT INTO offline_attempts VALUES (?, ?, ?, 'running', ?, NULL)
                       ON CONFLICT(key) DO UPDATE SET attempt=excluded.attempt, state='running',
                       updated=excluded.updated, receipt=NULL""", (key, attempt, version, _now().isoformat()))
            return attempt, None

    def finish(self, key, attempt, state, receipt=None):
        with self.transaction() as db:
            result = db.execute("""UPDATE offline_attempts SET state=?, updated=?, receipt=?
                WHERE key=? AND attempt=? AND state IN ('running', 'uncertain')""",
                (state, _now().isoformat(), json.dumps(receipt) if receipt else None, key, attempt))
            if result.rowcount != 1:
                raise ValueError("Attempt changed or was already reconciled")

    def reconcile(self, key):
        row = self.show(key)
        if not row or row["state"] not in {"running", "uncertain"}:
            raise ValueError("No unresolved offline attempt")
        path = self.directory / row["attempt"] / "receipt.json"
        if not path.is_file():
            raise ValueError("No local receipt; keep this attempt unresolved")
        receipt = validate_receipt(json.loads(path.read_text(encoding="utf-8")), row["attempt"])
        self.finish(key, row["attempt"], "confirmed", receipt)
        return receipt


def validate_receipt(receipt, attempt):
    if (receipt.get("mode") != "simulation" or receipt.get("external_contact") is not False
            or receipt.get("confirmation") != "SIM-" + attempt
            or receipt.get("verified") is not True or receipt.get("attachment_count") != 1
            or receipt.get("invalid_before") is not True or receipt.get("dynamic_field_verified") is not True):
        raise ValueError("Invalid offline confirmation")
    return receipt


def run_fixture(journal, key, node, runner=subprocess.run):
    if not re.fullmatch(r"[a-zA-Z0-9_-]{1,64}", key):
        raise ValueError("Invalid offline acceptance key")
    version = hashlib.sha256(SCRIPT.read_bytes()).hexdigest()
    attempt, existing = journal.claim(key, version)
    if existing:
        return existing
    try:
        process = runner([node, str(SCRIPT), attempt, str(journal.directory / attempt)],
                         stdout=subprocess.PIPE, stderr=subprocess.PIPE, encoding="utf-8",
                         timeout=45, check=False, env=os.environ.copy())
    except FileNotFoundError:
        journal.finish(key, attempt, "retryable")
        raise ValueError("Node could not start. A new local attempt is safe.") from None
    except (subprocess.TimeoutExpired, OSError):
        journal.finish(key, attempt, "uncertain")
        raise ValueError("Browser result uncertain. Reconcile the offline attempt before proceeding.") from None
    try:
        if process.returncode:
            raise ValueError("Browser exited with an error")
        receipt = validate_receipt(json.loads(process.stdout), attempt)
    except (ValueError, TypeError, AttributeError):
        journal.finish(key, attempt, "uncertain")
        raise ValueError("Browser confirmation missing or invalid. Automatic retries are disabled.") from None
    journal.finish(key, attempt, "confirmed", receipt)
    return receipt


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--out", type=Path, default=Path("data/applications/browser-sandbox"))
    parser.add_argument("--node", default="node")
    parser.add_argument("action", choices=("run", "show", "reconcile"))
    parser.add_argument("key")
    args = parser.parse_args(argv)
    try:
        journal = BrowserJournal(args.out)
        if args.action == "run":
            value = run_fixture(journal, args.key, args.node)
        elif args.action == "reconcile":
            value = journal.reconcile(args.key)
        else:
            value = journal.show(args.key)
        print(json.dumps(value, indent=2))
    except (OSError, ValueError, sqlite3.Error) as exc:
        parser.exit(1, f"Offline browser: {exc}\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
