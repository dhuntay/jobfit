import hashlib
import json
import sqlite3
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path

from .schemas import Assessment, Profile

SCHEMA = """
CREATE TABLE IF NOT EXISTS jobs (
    id INTEGER PRIMARY KEY,
    body_sha256 TEXT NOT NULL UNIQUE,
    body TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS evaluations (
    id INTEGER PRIMARY KEY,
    job_id INTEGER NOT NULL REFERENCES jobs(id),
    created_utc TEXT NOT NULL,
    model TEXT NOT NULL,
    rubric_version TEXT NOT NULL,
    profile_json TEXT NOT NULL,
    assessment_json TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS evaluations_job_id ON evaluations(job_id);
"""


class Store:
    def __init__(self, path: Path) -> None:
        self.path = path

    def connect(self) -> sqlite3.Connection:
        db = sqlite3.connect(self.path, timeout=10)
        db.row_factory = sqlite3.Row
        db.execute("PRAGMA foreign_keys = ON")
        return db

    def save(
        self, posting: str, profile: Profile, assessment: Assessment,
        model: str, rubric_version: str,
    ) -> int:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        digest = hashlib.sha256(posting.encode("utf-8")).hexdigest()
        with closing(self.connect()) as db:
            db.executescript(SCHEMA)
            with db:
                db.execute(
                    "INSERT INTO jobs(body_sha256, body) VALUES (?, ?) "
                    "ON CONFLICT(body_sha256) DO NOTHING",
                    (digest, posting),
                )
                job_id = db.execute(
                    "SELECT id FROM jobs WHERE body_sha256 = ?", (digest,)
                ).fetchone()["id"]
                cursor = db.execute(
                    """INSERT INTO evaluations
                       (job_id, created_utc, model, rubric_version, profile_json, assessment_json)
                       VALUES (?, ?, ?, ?, ?, ?)""",
                    (job_id, datetime.now(timezone.utc).isoformat(timespec="seconds"),
                     model, rubric_version, profile.model_dump_json(), assessment.model_dump_json()),
                )
                assert cursor.lastrowid is not None
                return cursor.lastrowid

    def list_recent(self, limit: int) -> list[dict]:
        if not self.path.is_file():
            return []
        with closing(self.connect()) as db:
            rows = db.execute(
                "SELECT id, job_id, created_utc, model, assessment_json "
                "FROM evaluations ORDER BY id DESC LIMIT ?", (limit,)
            )
            return [self.decode(row) for row in rows]

    def get(self, evaluation_id: int) -> dict | None:
        if not self.path.is_file():
            return None
        with closing(self.connect()) as db:
            row = db.execute(
                """SELECT evaluations.*, jobs.body AS job_description
                   FROM evaluations JOIN jobs ON evaluations.job_id = jobs.id
                   WHERE evaluations.id = ?""", (evaluation_id,)
            ).fetchone()
            return self.decode(row) if row else None

    @staticmethod
    def decode(row: sqlite3.Row) -> dict:
        result = dict(row)
        result["assessment"] = json.loads(result.pop("assessment_json"))
        if "profile_json" in result:
            result["profile"] = json.loads(result.pop("profile_json"))
        return result
