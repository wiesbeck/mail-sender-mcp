import json

import pytest
import yaml
from starlette.testclient import TestClient

import container_server


def write_config(tmp_path, *, direct=True, tunnel=True, same_token=False):
    password = tmp_path / "imap-password"
    password.write_text("synthetic-password\n", encoding="utf-8")
    direct_token = tmp_path / "direct-token"
    tunnel_token = tmp_path / "tunnel-token"
    direct_token.write_text("direct-token-0123456789-abcdefgh\n", encoding="ascii")
    tunnel_token.write_text(
        ("direct-token-0123456789-abcdefgh" if same_token else "tunnel-token-0123456789-abcdefgh") + "\n",
        encoding="ascii",
    )
    config = {
        "version": 1,
        "default_identity": "fixture",
        "identities": {"fixture": {"name": "Fixture", "email": "sender@example.invalid"}},
        "imap": {
            "host": "imap.example.invalid",
            "port": 993,
            "username": "sender@example.invalid",
            "password_file": str(password),
            "timeout": 5,
            "folders": {"drafts": "Drafts"},
        },
        "access": {},
    }
    if direct:
        config["access"]["direct_token_file"] = str(direct_token)
    if tunnel:
        config["access"]["tunnel_token_file"] = str(tunnel_token)
    path = tmp_path / "sender.yaml"
    path.write_text(yaml.safe_dump(config), encoding="utf-8")
    return path, direct_token.read_text().strip(), tunnel_token.read_text().strip()


def test_requires_at_least_one_access_mode(tmp_path):
    path, _, _ = write_config(tmp_path, direct=False, tunnel=False)
    with pytest.raises((ValueError, RuntimeError)):
        container_server.create_app(path)


def test_rejects_same_token_for_direct_and_tunnel(tmp_path):
    path, _, _ = write_config(tmp_path, same_token=True)
    with pytest.raises((ValueError, RuntimeError)):
        container_server.create_app(path)


@pytest.mark.parametrize("case", ["missing_password", "missing_token", "short_token", "non_ascii_token"])
def test_rejects_invalid_secret_files(tmp_path, case):
    path, _, _ = write_config(tmp_path)
    config = yaml.safe_load(path.read_text(encoding="utf-8"))
    if case == "missing_password":
        config["imap"]["password_file"] = str(tmp_path / "absent")
    else:
        token_path = tmp_path / "direct-token"
        if case == "missing_token":
            token_path.unlink()
        elif case == "short_token":
            token_path.write_text("too-short", encoding="ascii")
        else:
            token_path.write_text("é" * 40, encoding="utf-8")
    path.write_text(yaml.safe_dump(config), encoding="utf-8")
    with pytest.raises((ValueError, RuntimeError, FileNotFoundError)):
        container_server.create_app(path)


def test_health_and_mcp_reject_missing_or_wrong_auth(tmp_path):
    path, _, tunnel = write_config(tmp_path)
    app = container_server.create_app(path)
    with TestClient(app, base_url="http://localhost") as client:
        assert client.get("/healthz").status_code == 200
        assert client.post("/mcp", json={"jsonrpc": "2.0", "id": 1, "method": "ping"}).status_code == 401
        assert client.post(
            "/mcp",
            headers={"Authorization": "Bearer wrong-token-0123456789-abcdefgh"},
            json={"jsonrpc": "2.0", "id": 1, "method": "ping"},
        ).status_code == 401
        assert client.post(
            "/mcp",
            headers={"X-Mail-Sender-Tunnel-Token": "wrong-token-0123456789-abcdefgh"},
            json={"jsonrpc": "2.0", "id": 1, "method": "ping"},
        ).status_code == 401
        assert client.post(
            "/mcp",
            headers={"Authorization": f"Bearer {tunnel}"},
            json={"jsonrpc": "2.0", "id": 1, "method": "ping"},
        ).status_code == 401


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


def test_direct_and_tunnel_reach_same_draft_backend(monkeypatch, tmp_path):
    path, direct, tunnel = write_config(tmp_path)
    appended = []

    def append(folder, message, *, config):
        assert config["host"] == "imap.example.invalid"
        appended.append((folder, message))
        return {"status": "saved", "uid": "7"}

    monkeypatch.setattr(container_server, "append_message", append)
    monkeypatch.setenv("REPLY_DRAFT_STATE_DB", str(tmp_path / "drafts.sqlite3"))
    app = container_server.create_app(path)
    direct_headers = {"Authorization": f"Bearer {direct}"}
    tunnel_headers = {"X-Mail-Sender-Tunnel-Token": tunnel}
    with TestClient(app, base_url="http://localhost") as client:
        direct_headers = _session(client, direct_headers)
        tunnel_headers = _session(client, tunnel_headers)
        direct_tools = _rpc(client, direct_headers, "tools/list")
        tunnel_tools = _rpc(client, tunnel_headers, "tools/list")
        names = {tool["name"] for tool in direct_tools["result"]["tools"]}
        assert "create_reply_draft" in names
        assert {tool["name"] for tool in tunnel_tools["result"]["tools"]} == names

        args = {
            "request_id": "56f816ac-005e-4895-96b4-be772abc10f5",
            "original_subject": "Container fixture",
            "body": "Synthetic reply.",
            "original_from": ["origin@example.invalid"],
            "original_message_id": "<parent@example.invalid>",
        }
        first = _rpc(client, direct_headers, "tools/call", {"name": "create_reply_draft", "arguments": args}, 2)
        replay = _rpc(client, tunnel_headers, "tools/call", {"name": "create_reply_draft", "arguments": args}, 3)

    assert first["result"]["content"] == replay["result"]["content"]
    assert len(appended) == 1
    assert appended[0][0] == "drafts"


@pytest.mark.parametrize("direct", [True, False])
def test_each_access_method_can_run_on_its_own(tmp_path, direct):
    path, direct_token, tunnel_token = write_config(tmp_path, direct=direct, tunnel=not direct)
    direct_headers = {"Authorization": f"Bearer {direct_token}"}
    tunnel_headers = {"X-Mail-Sender-Tunnel-Token": tunnel_token}
    enabled, disabled = (direct_headers, tunnel_headers) if direct else (tunnel_headers, direct_headers)

    with TestClient(container_server.create_app(path), base_url="http://127.0.0.1:8000") as client:
        tools = _rpc(client, _session(client, enabled), "tools/list")
        assert "preview_reply_all" in {tool["name"] for tool in tools["result"]["tools"]}
        assert client.post("/mcp", headers=disabled, json={}).status_code == 401


def test_rejects_untrusted_origin_even_with_valid_token(tmp_path):
    path, direct, _ = write_config(tmp_path, tunnel=False)
    headers = {
        "Authorization": f"Bearer {direct}",
        "Accept": "application/json, text/event-stream",
        "Origin": "https://untrusted.example.invalid",
    }
    with TestClient(container_server.create_app(path), base_url="http://127.0.0.1:8000") as client:
        response = client.post("/mcp", headers=headers, json={"jsonrpc": "2.0", "id": 1, "method": "ping"})
        assert response.status_code == 403
