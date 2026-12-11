import hashlib
import json
import os
import sqlite3
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path
from uuid import UUID


def _database_path(config):
    value = config.get("send_db") if isinstance(config, dict) else None
    if not isinstance(value, str) or not value:
        raise ValueError("send_db must be an explicit path")
    path = Path(value).expanduser()
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    try:
        path.parent.chmod(0o700)
    except OSError:
        pass
    return path


def timestamp():
    return datetime.now(timezone.utc).isoformat()


def connect(config):
    path = _database_path(config)
    db = sqlite3.connect(str(path), timeout=15)
    os.chmod(path, 0o600)
    db.row_factory = sqlite3.Row
    db.execute("""
        CREATE TABLE IF NOT EXISTS send_requests (
            request_id TEXT PRIMARY KEY,
            payload_hash TEXT NOT NULL,
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL,
            state TEXT NOT NULL,
            metadata_json TEXT NOT NULL,
            result_json TEXT
        )
    """)
    db.commit()
    return db


def execute_once(config, request_id, payload, operation):
    request_id = str(UUID(request_id))
    payload_json = json.dumps(payload, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
    payload_hash = hashlib.sha256(payload_json.encode("utf-8")).hexdigest()
    metadata = {key: value for key, value in payload.items() if key != "body"}
    with closing(connect(config)) as db, db:
        db.execute("BEGIN IMMEDIATE")
        existing = db.execute("SELECT * FROM send_requests WHERE request_id=?", (request_id,)).fetchone()
        if existing:
            if existing["payload_hash"] != payload_hash:
                return {"request_id": request_id, "status": "idempotency_conflict", "warning": "Request ID already used with different content."}
            if existing["result_json"]:
                result = json.loads(existing["result_json"])
                result["replayed"] = True
                return result
            return {"request_id": request_id, "status": "processing_or_unknown", "warning": "Previous request may have been sent. Do not retry."}
        now = timestamp()
        db.execute("INSERT INTO send_requests (request_id,payload_hash,created_at,updated_at,state,metadata_json) VALUES (?,?,?,?,?,?)",
                   (request_id, payload_hash, now, now, "processing", json.dumps(metadata, ensure_ascii=False)))
    try:
        result = operation()
    except Exception as exc:
        result = {"status": "processing_or_unknown", "error": type(exc).__name__, "warning": "Do not automatically retry."}
    result["request_id"] = request_id
    result["replayed"] = False
    try:
        with closing(connect(config)) as db, db:
            db.execute("UPDATE send_requests SET state=?,updated_at=?,result_json=? WHERE request_id=?",
                       (result.get("status", "unknown"), timestamp(), json.dumps(result, ensure_ascii=False), request_id))
    except sqlite3.Error:
        result["audit_status"] = "update_failed"
        result["audit_warning"] = "Audit update failed. Do not resend the message."
    return result
