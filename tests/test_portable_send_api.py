import json

import yaml
from starlette.testclient import TestClient

import container_server
import gate
import mail_tools


def _send_config(tmp_path):
    def secret(name, value):
        path = tmp_path / name
        path.write_text(value, encoding="ascii")
        return str(path)

    config = {
        "version": 1,
        "mode": "send",
        "default_identity": "fixture",
        "identities": {
            "fixture": {
                "name": "Fixture Sender",
                "email": "sender@example.invalid",
                "signing": {
                    "certificate_file": secret("certificate.p12", "placeholder certificate"),
                    "password_file": secret("certificate-password", "synthetic-signing-password"),
                },
            }
        },
        "imap": {
            "host": "imap.example.invalid",
            "port": 993,
            "username": "sender@example.invalid",
            "password_file": secret("imap-password", "synthetic-imap-password"),
            "timeout": 5,
            "folders": {"drafts": "Drafts", "sent": "Sent"},
        },
        "smtp": {
            "host": "smtp.example.invalid",
            "port": 465,
            "username": "sender@example.invalid",
            "password_file": secret("smtp-password", "synthetic-smtp-password"),
            "timeout": 5,
            "tls_mode": "implicit",
        },
        "access": {"direct_token_file": secret("direct-token", "direct-token-0123456789-abcdefgh")},
    }
    path = tmp_path / "settings.yaml"
    path.write_text(yaml.safe_dump(config), encoding="utf-8")
    return path, "direct-token-0123456789-abcdefgh"


def _rpc(client, headers, method, params=None, request_id=1):
    protocol_headers = {} if method == "initialize" else {"MCP-Protocol-Version": "2025-03-26"}
    response = client.post(
        "/mcp",
        headers={"Accept": "application/json, text/event-stream", **protocol_headers, **headers},
        json={"jsonrpc": "2.0", "id": request_id, "method": method, "params": params or {}},
    )
    assert response.status_code == 200, response.text
    body = response.text
    if body.startswith("data:"):
        body = next(line[6:].strip() for line in body.splitlines() if line.startswith("data:"))
    return json.loads(body)


def _session(client, headers):
    initialized = _rpc(
        client,
        headers,
        "initialize",
        {
            "protocolVersion": "2025-03-26",
            "capabilities": {},
            "clientInfo": {"name": "fixture", "version": "1"},
        },
        0,
    )
    response = client.post(
        "/mcp",
        headers={"Accept": "application/json, text/event-stream", "MCP-Protocol-Version": "2025-03-26", **headers},
        json={"jsonrpc": "2.0", "method": "notifications/initialized"},
    )
    session_id = response.headers.get("mcp-session-id")
    assert initialized["result"]["protocolVersion"]
    return {**headers, **({"MCP-Session-Id": session_id} if session_id else {})}


def _tool(client, headers, name, arguments, request_id):
    response = _rpc(
        client,
        headers,
        "tools/call",
        {"name": name, "arguments": arguments},
        request_id,
    )
    result = response["result"]
    if "structuredContent" in result:
        return result["structuredContent"]
    return json.loads(result["content"][0]["text"])


def test_send_mode_exposes_api_and_requires_exact_operator_approval(monkeypatch, tmp_path):
    path, token = _send_config(tmp_path)
    monkeypatch.setenv("MAIL_SENDER_SEND_DB", str(tmp_path / "send.sqlite3"))
    delivered = []

    def fake_send(*, config, **payload):
        delivered.append((config, payload))
        return {"status": "accepted", "message_id": "<synthetic@example.invalid>"}

    monkeypatch.setattr(mail_tools, "send_message", fake_send)
    settings = container_server.load_settings(path)
    config = container_server.send_config(settings)
    request_id = "56f816ac-005e-4895-96b4-be772abc10f5"
    headers = {"Authorization": f"Bearer {token}"}

    with TestClient(container_server.create_app(path), base_url="http://localhost") as client:
        headers = _session(client, headers)
        names = {tool["name"] for tool in _rpc(client, headers, "tools/list")["result"]["tools"]}
        assert {"list_accounts", "check_status", "list_certificates", "get_audit_report", "prepare_email", "send_email", "get_send_status"} <= names

        prepared = _tool(
            client,
            headers,
            "prepare_email",
            {
                "request_id": request_id,
                "to": ["recipient@example.invalid"],
                "subject": "Synthetic integration test",
                "body": "This message must not reach a real SMTP server.",
            },
            2,
        )
        assert prepared["status"] == "awaiting_approval"
        assert prepared["sha256"]

        before_approval = _tool(client, headers, "send_email", {"request_id": request_id}, 3)
        assert before_approval["status"] == "awaiting_approval"
        assert delivered == []

        approval = gate.approve(config, request_id, prepared["sha256"])
        assert approval["status"] == "ready"
        sent = _tool(client, headers, "send_email", {"request_id": request_id}, 4)
        replay = _tool(client, headers, "send_email", {"request_id": request_id}, 5)

    assert sent["status"] == "accepted"
    assert replay["status"] == "accepted"
    assert replay.get("replayed") is True
    assert len(delivered) == 1


def test_send_mode_supports_unsigned_identity_text_signature_and_no_operator_gate(monkeypatch, tmp_path):
    path, token = _send_config(tmp_path)
    raw_config = yaml.safe_load(path.read_text(encoding="utf-8"))
    raw_config["identities"]["fixture"].pop("signing")
    raw_config["identities"]["fixture"]["signature"] = "Fixture signature"
    raw_config.setdefault("security", {})["operator_approval"] = False
    path.write_text(yaml.safe_dump(raw_config), encoding="utf-8")
    monkeypatch.setenv("MAIL_SENDER_SEND_DB", str(tmp_path / "unsigned-send.sqlite3"))
    delivered = []

    def fake_send(*, config, **payload):
        delivered.append((config, payload))
        return {"status": "accepted", "message_id": "<synthetic@example.invalid>"}

    monkeypatch.setattr(mail_tools, "send_message", fake_send)
    request_id = "ae1673e0-6e8f-40c3-9c2a-133850b164fd"
    headers = {"Authorization": f"Bearer {token}"}

    with TestClient(container_server.create_app(path), base_url="http://localhost") as client:
        headers = _session(client, headers)
        prepared = _tool(
            client,
            headers,
            "prepare_email",
            {
                "request_id": request_id,
                "to": ["recipient@example.invalid"],
                "subject": "Unsigned synthetic integration test",
                "body": "Original body",
            },
            2,
        )
        assert prepared["status"] == "ready"
        body = prepared["preview"]["message"]["body"]
        assert body.count("Fixture signature") == 1
        assert body.startswith("Original body")
        assert prepared["preview"]["message"]["sign"] is False

        sent = _tool(client, headers, "send_email", {"request_id": request_id}, 3)

    assert sent["status"] == "accepted"
    assert len(delivered) == 1
    assert delivered[0][1]["sign"] is False
    assert delivered[0][1]["body"].count("Fixture signature") == 1
