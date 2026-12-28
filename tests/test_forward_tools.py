import sqlite3
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
import yaml
from starlette.testclient import TestClient

import container_server
import gate
import inbox
import mailer
from test_forward_send import FRIEND, SOURCE, FakeSMTP
from test_inbox import NOW, FakeIMAP
from test_portable_send_api import _rpc, _send_config, _session, _tool

REQUEST_ID = "56f816ac-005e-4895-96b4-be772abc10f5"


class Server:
    def __init__(self, monkeypatch, tmp_path, forwarding):
        self.path, token = _send_config(tmp_path)
        raw = yaml.safe_load(self.path.read_text(encoding="utf-8"))
        raw["identities"]["fixture"].pop("signing")
        raw["security"] = {"approval_for_all": False, "trusted_recipients": [FRIEND]}
        if forwarding is not None:
            raw["forwarding"] = forwarding
        self.path.write_text(yaml.safe_dump(raw), encoding="utf-8")
        self.database = tmp_path / "send.sqlite3"
        monkeypatch.setenv("MAIL_SENDER_SEND_DB", str(self.database))
        monkeypatch.setenv("REPLY_DRAFT_STATE_DB", str(tmp_path / "drafts.sqlite3"))
        age = NOW - (datetime.now(timezone.utc) - timedelta(minutes=5))
        self.imap = FakeIMAP({5: (age, SOURCE)})
        self.smtp = FakeSMTP()
        monkeypatch.setattr(inbox.imaplib, "IMAP4_SSL", lambda *a, **k: self.imap)
        monkeypatch.setattr(mailer, "_smtp_connection", lambda _settings: self.smtp)
        monkeypatch.setattr(mailer, "append_message", lambda *a, **k: {"status": "saved"})
        self.config = container_server.send_config(container_server.load_settings(self.path))
        self.headers = {"Authorization": f"Bearer {token}"}

    def __enter__(self):
        self.client = TestClient(container_server.create_app(self.path), base_url="http://localhost")
        self.client.__enter__()
        self.headers = _session(self.client, self.headers)
        return self

    def __exit__(self, *args):
        return self.client.__exit__(*args)

    def tools(self):
        return {tool["name"]: tool for tool in _rpc(self.client, self.headers, "tools/list")["result"]["tools"]}

    def call(self, name, **arguments):
        return _tool(self.client, self.headers, name, arguments, 2)

    def call_raw(self, name, **arguments):
        return _rpc(self.client, self.headers, "tools/call", {"name": name, "arguments": arguments}, 2)["result"]


@pytest.fixture
def start(monkeypatch, tmp_path):
    return lambda forwarding={}: Server(monkeypatch, tmp_path, forwarding)


def test_tools_require_forwarding_section(start):
    forwarding_tools = {"find_recent_emails", "prepare_forward"}
    with start(None) as server:
        without = server.tools()
    with start() as server:
        with_section = server.tools()
    assert set(with_section) - set(without) == forwarding_tools
    assert with_section["find_recent_emails"]["annotations"]["readOnlyHint"] is True
    assert with_section["prepare_forward"]["annotations"]["destructiveHint"] is False


def test_find_prepare_send_for_trusted_recipient(start):
    with start() as server:
        found = server.call("find_recent_emails", subject="reservierung")
        assert [message["subject"] for message in found["messages"]] == ["Reservierung"]
        prepared = server.call(
            "prepare_forward", request_id=REQUEST_ID, message_ref=found["messages"][0]["message_ref"],
            to=[FRIEND], note="Unser Tisch",
        )
        assert prepared["status"] == "ready"
        assert prepared["preview"]["message"]["subject"] == "Fwd: Reservierung"
        assert "EINDEUTIGER-AUSZUG" in prepared["preview"]["excerpt"]["text"]
        assert server.smtp.sent == []
        assert server.call("send_email", request_id=REQUEST_ID)["status"] == "accepted"
        assert server.call("get_send_status", request_id=REQUEST_ID)["status"] == "accepted"
    assert [recipients for recipients, _ in server.smtp.sent] == [[FRIEND]]


def test_unknown_recipient_needs_operator(start):
    with start() as server:
        prepared = server.call(
            "prepare_forward", request_id=REQUEST_ID, message_ref="777:5", to=["unknown@example.invalid"]
        )
        assert prepared["status"] == "awaiting_approval"
        assert server.call("send_email", request_id=REQUEST_ID)["status"] == "awaiting_approval"
        assert server.smtp.sent == []
        gate.approve(server.config, REQUEST_ID, prepared["sha256"])
        assert server.call("send_email", request_id=REQUEST_ID)["status"] == "accepted"


@pytest.mark.parametrize("name, arguments", [
    ("find_recent_emails", {}),
    ("prepare_forward", {"request_id": REQUEST_ID, "message_ref": "777:5", "to": [FRIEND]}),
])
def test_inbox_failure_is_a_tool_error(start, name, arguments):
    with start() as server:
        server.imap.fail = "login"
        result = server.call_raw(name, **arguments)
    assert result["isError"] is True
    assert "inbox_unavailable" in result["content"][0]["text"]
    assert "private server text" not in result["content"][0]["text"]


def test_audit_records_access_without_search_terms(start):
    with start() as server:
        server.call("find_recent_emails", sender="geheimer-suchbegriff")
        server.call("prepare_forward", request_id=REQUEST_ID, message_ref="777:5", to=[FRIEND])
    with sqlite3.connect(server.database) as db:
        events = db.execute("SELECT phase, request_id, status FROM audit_events ORDER BY id").fetchall()
        dump = "\n".join(db.iterdump())
    assert events == [("inbox_search", None, "ok"), ("forward_source", REQUEST_ID, "ok"), ("prepare", REQUEST_ID, "ready")]
    assert "geheimer-suchbegriff" not in dump


def test_repeated_prepare_after_sending_reports_the_result(start):
    arguments = {"request_id": REQUEST_ID, "message_ref": "777:5", "to": [FRIEND]}
    with start() as server:
        server.call("prepare_forward", **arguments)
        server.imap.messages.clear()
        assert server.call_raw("prepare_forward", **arguments)["isError"] is True
        assert server.call("send_email", request_id=REQUEST_ID)["error"] == "source_unavailable"
        assert server.call("prepare_forward", **arguments)["status"] == "not_sent"


def test_send_description_allows_new_request_after_not_sent(start):
    with start() as server:
        description = " ".join(server.tools()["send_email"]["description"].split())
    assert "After not_sent, nothing was submitted and a new UUID is safe." in description


def test_image_contains_every_module():
    root = Path(__file__).parents[1]
    copied = (root / "Dockerfile").read_text(encoding="utf-8").split()
    allowed = (root / ".dockerignore").read_text(encoding="utf-8").splitlines()
    modules = {f"app/{path.name}" for path in (root / "app").glob("*.py")}
    assert modules - set(copied) == set() and "app/console_templates" in copied
    assert modules - {line.removeprefix("!") for line in allowed if line.startswith("!")} == set()
