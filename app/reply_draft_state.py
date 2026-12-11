import json
import os
import sqlite3
from contextlib import closing, contextmanager
from pathlib import Path


class ReplyDraftState:
    """Persistent claim and outcome for each reply draft in the configured mailbox."""

    def __init__(self):
        default_path = Path.home() / ".local/state/mail-sender-mcp/reply-drafts.sqlite3"
        self.path = Path(os.environ.get("REPLY_DRAFT_STATE_DB", default_path))

    @contextmanager
    def _connect(self):
        self.path.parent.mkdir(parents=True, mode=0o700, exist_ok=True)
        os.close(os.open(self.path, os.O_CREAT | os.O_WRONLY, 0o600))
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute("""
                CREATE TABLE IF NOT EXISTS reply_drafts (
                    request_id TEXT PRIMARY KEY NOT NULL,
                    fingerprint TEXT NOT NULL,
                    outcome TEXT NOT NULL
                )
            """)
            yield db

    def reserve(self, request_id, fingerprint, initial):
        """Return the existing outcome, or None to grant the sole APPEND attempt."""
        with self._connect() as db:
            claimed = db.execute(
                """
                INSERT INTO reply_drafts (request_id, fingerprint, outcome)
                VALUES (?, ?, ?)
                ON CONFLICT(request_id) DO NOTHING
                """,
                (request_id, fingerprint, json.dumps(initial)),
            )
            if claimed.rowcount:
                return None
            previous_fingerprint, outcome = db.execute(
                "SELECT fingerprint, outcome FROM reply_drafts WHERE request_id = ?",
                (request_id,),
            ).fetchone()
            if fingerprint != previous_fingerprint:
                raise ValueError("Request ID is already bound to a different reply draft")
            return json.loads(outcome)

    def get(self, request_id):
        if not self.path.exists():
            return None
        with self._connect() as db:
            row = db.execute(
                "SELECT outcome FROM reply_drafts WHERE request_id = ?", (request_id,)
            ).fetchone()
            return json.loads(row[0]) if row else None

    def finish(self, request_id, outcome):
        # A confirmed save takes precedence over an uncertain APPEND response.
        with self._connect() as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute(
                "SELECT outcome FROM reply_drafts WHERE request_id = ?", (request_id,)
            ).fetchone()
            current = json.loads(row[0])
            if current["status"] == "saved":
                return current
            db.execute(
                "UPDATE reply_drafts SET outcome = ? WHERE request_id = ?",
                (json.dumps(outcome), request_id),
            )
            return outcome
