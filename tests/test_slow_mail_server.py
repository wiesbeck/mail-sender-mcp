"""A mail server that hangs must not hold up anything else, and nothing may happen twice."""

import asyncio
import json
import threading
import time
from concurrent.futures import ThreadPoolExecutor

import httpx
from starlette.testclient import TestClient

import container_server
import gate
import mail_tools
from test_container_server import _session, write_config
from test_portable_send_api import _send_config, _tool

REPLY = {
    "request_id": "56f816ac-005e-4895-96b4-be772abc10f5",
    "original_subject": "Slow server",
    "body": "Synthetic reply.",
    "original_from": ["origin@example.invalid"],
    "original_message_id": "<parent@example.invalid>",
}
LIMIT = 10  # seconds until a stuck test lets go by itself


class Hanging:
    """A call to the mail server that lasts until the test releases it."""

    def __init__(self, result):
        self.result, self.calls = result, 0
        self.entered, self.release, self._lock = threading.Semaphore(0), threading.Event(), threading.Lock()

    def __call__(self, *args, **kwargs):
        with self._lock:
            self.calls += 1
        self.entered.release()
        self.release.wait(LIMIT)
        return dict(self.result)


def _drafts(monkeypatch, tmp_path):
    path, token, _ = write_config(tmp_path, tunnel=False)
    hanging = Hanging({"status": "saved", "uid": "7"})
    monkeypatch.setattr(container_server, "append_message", hanging)
    monkeypatch.setenv("REPLY_DRAFT_STATE_DB", str(tmp_path / "drafts.sqlite3"))
    return container_server.create_app(path), {"Authorization": f"Bearer {token}"}, hanging


def test_health_and_local_tools_answer_while_every_mail_thread_waits(monkeypatch, tmp_path):
    app, headers, hanging = _drafts(monkeypatch, tmp_path)
    count = container_server._THREADS
    with TestClient(app, base_url="http://localhost") as client, ThreadPoolExecutor(count + 1) as pool:
        headers = _session(client, headers)
        draft = {"subject": "Draft", "body": "Synthetic"}
        waiting = [pool.submit(_tool, client, headers, "create_draft", draft, n) for n in range(count + 1)]
        try:
            assert all(hanging.entered.acquire(timeout=LIMIT) for _ in range(count))
            started = time.monotonic()
            assert client.get("/healthz").status_code == 200
            found = _tool(client, headers, "suggest_reply_identity", {"original_to": ["sender@example.invalid"]}, 50)
            assert time.monotonic() - started < 2
            assert found["identity"] == "fixture"
            assert hanging.calls == count
        finally:
            hanging.release.set()
        assert [task.result()["status"] for task in waiting] == ["saved"] * (count + 1)


def test_same_reply_at_the_same_time_is_saved_once(monkeypatch, tmp_path):
    app, headers, hanging = _drafts(monkeypatch, tmp_path)
    with TestClient(app, base_url="http://localhost") as client, ThreadPoolExecutor(1) as pool:
        headers = _session(client, headers)
        first = pool.submit(_tool, client, headers, "create_reply_draft", REPLY, 1)
        try:
            assert hanging.entered.acquire(timeout=LIMIT)
            second = _tool(client, headers, "create_reply_draft", REPLY, 2)
        finally:
            hanging.release.set()
        assert second["status"] == "save_unknown"
        assert first.result()["status"] == "saved"
        assert _tool(client, headers, "create_reply_draft", REPLY, 3)["status"] == "saved"
    assert hanging.calls == 1


def test_same_message_at_the_same_time_is_sent_once(monkeypatch, tmp_path):
    path, token = _send_config(tmp_path)
    monkeypatch.setenv("MAIL_SENDER_SEND_DB", str(tmp_path / "send.sqlite3"))
    hanging = Hanging({"status": "accepted", "message_id": "<synthetic@example.invalid>"})
    monkeypatch.setattr(mail_tools, "send_message", hanging)
    config = container_server.send_config(container_server.load_settings(path))
    request = {"request_id": REPLY["request_id"]}
    message = {**request, "to": ["recipient@example.invalid"], "subject": "Once", "body": "Synthetic"}
    with TestClient(container_server.create_app(path), base_url="http://localhost") as client, ThreadPoolExecutor(6) as pool:
        headers = _session(client, {"Authorization": f"Bearer {token}"})
        digest = _tool(client, headers, "prepare_email", message, 1)["sha256"]
        gate.approve(config, request["request_id"], digest)
        sends = [pool.submit(_tool, client, headers, "send_email", request, n) for n in range(2, 8)]
        try:
            assert hanging.entered.acquire(timeout=LIMIT)
            assert _tool(client, headers, "get_send_status", request, 9)["status"] == "processing_or_unknown"
        finally:
            hanging.release.set()
        outcomes = [task.result()["status"] for task in sends]
        assert set(outcomes) <= {"accepted", "processing_or_unknown"} and "accepted" in outcomes
        assert _tool(client, headers, "send_email", request, 10)["status"] == "accepted"
    assert hanging.calls == 1


def test_outcome_is_recorded_when_the_client_has_gone(monkeypatch, tmp_path):
    app, headers, hanging = _drafts(monkeypatch, tmp_path)
    headers = {**headers, "Accept": "application/json, text/event-stream", "MCP-Protocol-Version": "2025-03-26"}

    def call(name, arguments):
        return {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": name, "arguments": arguments}}

    async def scenario():
        transport = httpx.ASGITransport(app=app)
        async with app.router.lifespan_context(app), httpx.AsyncClient(transport=transport, base_url="http://localhost") as client:
            request = asyncio.create_task(client.post("/mcp", headers=headers, json=call("create_reply_draft", REPLY)))
            assert await asyncio.to_thread(hanging.entered.acquire, timeout=LIMIT)
            request.cancel()
            await asyncio.sleep(0.1)
            hanging.release.set()
            await asyncio.gather(request, return_exceptions=True)
            status = call("get_reply_draft_status", {"request_id": REPLY["request_id"]})
            for _ in range(50):
                answer = (await client.post("/mcp", headers=headers, json=status)).json()["result"]
                found = json.loads(answer["content"][0]["text"])
                if found["status"] == "saved":
                    return found
                await asyncio.sleep(0.05)
            return found

    # Without a recorded outcome the status would ask the mail server, which this test does not have.
    monkeypatch.setattr(container_server, "find_draft", lambda *args, **kwargs: None)
    assert asyncio.run(scenario())["status"] == "saved"
    assert hanging.calls == 1
