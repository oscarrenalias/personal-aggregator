"""Durable, single-host delivery receipts. The pre-send commit is fail-closed."""

from contextlib import closing
from datetime import UTC, datetime
from pathlib import Path
import sqlite3

SCHEMA = """
CREATE TABLE IF NOT EXISTS receipts (
    destination TEXT NOT NULL,
    timezone TEXT NOT NULL,
    report_date TEXT NOT NULL,
    status TEXT NOT NULL CHECK (status IN ('ambiguous', 'confirmed', 'unsent')),
    updated_at TEXT NOT NULL,
    detail TEXT NOT NULL,
    message_id TEXT,
    PRIMARY KEY (destination, timezone, report_date)
)
"""


class DeliveryReceipts:
    def __init__(self, path: Path):
        self.path = path
        with closing(self.connect()) as db, db:
            db.execute(SCHEMA)

    def connect(self):
        db = sqlite3.connect(self.path, timeout=15)
        db.execute("PRAGMA synchronous = FULL")
        return db

    def status(self, key: tuple[str, str, str]) -> str | None:
        with closing(self.connect()) as db:
            row = db.execute(
                "SELECT status FROM receipts WHERE destination=? AND timezone=? AND report_date=?", key,
            ).fetchone()
        return row[0] if row is not None else None

    def reserve(self, key: tuple[str, str, str], operation_id: str) -> str:
        """Return reserved to exactly one writer. Persist ambiguity before dispatch."""
        with closing(self.connect()) as db, db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute(
                "SELECT status FROM receipts WHERE destination=? AND timezone=? AND report_date=?", key,
            ).fetchone()
            if row is not None and row[0] != "unsent":
                return row[0]
            db.execute(
                """
                INSERT INTO receipts VALUES (?, ?, ?, 'ambiguous', ?, ?, NULL)
                ON CONFLICT (destination, timezone, report_date) DO UPDATE SET
                    status=excluded.status, updated_at=excluded.updated_at, detail=excluded.detail, message_id=NULL
                """,
                (*key, datetime.now(UTC).isoformat(), f"Gateway operation {operation_id}"),
            )
            return "reserved"

    def finish(self, key, status, detail, message_id=None):
        with closing(self.connect()) as db, db:
            changed = db.execute(
                """
                UPDATE receipts SET status=?, updated_at=?, detail=detail || '. ' || ?, message_id=?
                WHERE destination=? AND timezone=? AND report_date=? AND status='ambiguous'
                """,
                (status, datetime.now(UTC).isoformat(), detail, message_id, *key),
            ).rowcount
            if changed != 1:
                raise RuntimeError("Delivery receipt changed before completion")
