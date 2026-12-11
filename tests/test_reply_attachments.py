import asyncio
import base64
import json
from email import policy
from email.parser import BytesParser

import draft_tools
import pytest
from mcp.server.fastmcp import FastMCP
from mcp.server.fastmcp.exceptions import ToolError


REQUEST_ID = "7e4041cf-50c0-4b9e-90b8-138251e6fe15"
REPLY = {
    "request_id": REQUEST_ID,
    "original_subject": "Fixture",
    "body": "Text",
    "original_from": ["from@example.invalid"],
    "original_message_id": "<parent@example.invalid>",
}
CONFIG = {
    "default_identity": "fixture",
    "identities": {
        "fixture": {"name": "Fixture", "email": "sender@example.invalid"}
    },
}


@pytest.fixture(autouse=True)
def private_draft_state(monkeypatch, tmp_path):
    monkeypatch.setenv("REPLY_DRAFT_STATE_DB", str(tmp_path / "drafts.sqlite3"))


def _encoded(filename, data, content_type=None):
    item = {"filename": filename, "base64_data": base64.b64encode(data).decode()}
    if content_type is not None:
        item["content_type"] = content_type
    return item


def _run_mcp(monkeypatch, attachments, *, calls=None):
    captured = []

    def store(folder, payload):
        captured.append((folder, payload))
        if calls is not None:
            calls.append(folder)
        return {"status": "saved", "uid": "9"}

    monkeypatch.setattr(draft_tools, "append_message", store)
    app = FastMCP("Reply attachment fixture")
    draft_tools.register_draft_tools(app, CONFIG)

    async def invoke():
        args = {**REPLY}
        if attachments is not None:
            args["attachments"] = attachments
        content = await app.call_tool("create_reply_draft", args)
        return json.loads(content[0].text)

    try:
        result = asyncio.run(invoke())
    except ToolError as error:
        result = error
    return result, captured


def test_mcp_reply_attachment_preserves_thread_and_reports_metadata(monkeypatch):
    data = b"synthetic attachment\x00bytes"
    result, captured = _run_mcp(
        monkeypatch, [_encoded("notes.bin", data, "application/x-fixture")]
    )

    folder, raw = captured[0]
    message = BytesParser(policy=policy.default).parsebytes(raw)
    part = next(part for part in message.iter_attachments())
    assert folder == "drafts"
    assert message["In-Reply-To"] == "<parent@example.invalid>"
    assert message["References"] == "<parent@example.invalid>"
    assert part.get_filename() == "notes.bin"
    assert part.get_content_type() == "application/x-fixture"
    assert part.get_payload(decode=True) == data
    assert result["attachments"] == [
        {"filename": "notes.bin", "content_type": "application/x-fixture", "size_bytes": len(data)}
    ]


@pytest.mark.parametrize(
    "attachments",
    [
        [_encoded(f"bad{name}", b"x")]
        for name in ("/name", "\\name", "../name", "name/child", "name\\child", "name\nchild")
    ]
    + [[_encoded(name, b"x")] for name in (".", "..")]
    + [
        [{"filename": "x.bin", "base64_data": "a***"}],
        [{"filename": "x.bin", "base64_data": "YQ==\n"}],
        [{"filename": "x.bin", "base64_data": "YQ==", "content_type": "text/plain; charset=utf-8"}],
        [{"filename": "x.bin", "base64_data": "YQ==", "content_type": "bad type"}],
        [_encoded("x.bin", b"")] * 6,
        [_encoded("x.bin", b"x" * (5 * 1024 * 1024 + 1))],
        [_encoded("x.bin", b"x" * (3 * 1024 * 1024)), _encoded("y.bin", b"y" * (2 * 1024 * 1024 + 1))],
    ],
)
def test_invalid_attachments_are_rejected_before_append(monkeypatch, attachments):
    result, captured = _run_mcp(monkeypatch, attachments)
    assert captured == []
    assert isinstance(result, ToolError)


def test_attachment_idempotency_uses_bytes_and_legacy_empty_input(monkeypatch):
    captured = []

    def store(folder, payload):
        captured.append((folder, payload))
        return {"status": "saved", "uid": "9"}

    monkeypatch.setattr(draft_tools, "append_message", store)
    app = FastMCP("Reply attachment idempotency fixture")
    draft_tools.register_draft_tools(app, CONFIG)
    attachment = _encoded("notes.txt", b"same bytes")

    async def invoke(attachments):
        args = {**REPLY}
        if attachments is not None:
            args["attachments"] = attachments
        content = await app.call_tool("create_reply_draft", args)
        return json.loads(content[0].text)

    async def exercise():
        first = await invoke([attachment])
        assert await invoke([_encoded("notes.txt", b"same bytes")]) == first
        with pytest.raises(ToolError):
            await invoke([_encoded("notes.txt", b"changed bytes")])
        with pytest.raises(ToolError):
            await invoke([])

    asyncio.run(exercise())
    assert len(captured) == 1


def test_missing_and_empty_attachments_share_legacy_fingerprint(monkeypatch):
    captured = []

    def store(folder, payload):
        captured.append((folder, payload))
        return {"status": "saved", "uid": "9"}

    monkeypatch.setattr(draft_tools, "append_message", store)
    app = FastMCP("Reply empty attachment fixture")
    draft_tools.register_draft_tools(app, CONFIG)

    async def invoke(attachments):
        args = {**REPLY}
        if attachments is not None:
            args["attachments"] = attachments
        content = await app.call_tool("create_reply_draft", args)
        return json.loads(content[0].text)

    async def exercise():
        first = await invoke(None)
        assert await invoke([]) == first

    asyncio.run(exercise())
    assert len(captured) == 1


@pytest.mark.parametrize("content_type", ["message/rfc822", "multipart/mixed"])
def test_non_discrete_mime_content_type_falls_back_to_octet_stream(monkeypatch, content_type):
    result, captured = _run_mcp(monkeypatch, [_encoded("mail.eml", b"nested message", content_type)])
    message = BytesParser(policy=policy.default).parsebytes(captured[0][1])
    part = next(message.iter_attachments())
    assert part.get_content_type() == "application/octet-stream"
    assert part.get_payload(decode=True) == b"nested message"
    assert result["attachments"][0]["content_type"] == "application/octet-stream"
