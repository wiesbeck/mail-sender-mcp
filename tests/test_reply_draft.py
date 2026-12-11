import json
from concurrent.futures import ThreadPoolExecutor
from email import policy
from email.parser import BytesParser
from threading import Event

import draft_tools
import pytest


REQUEST_ID = "56f816ac-005e-4895-96b4-be772abc10f5"
REPLY = {
    "request_id": REQUEST_ID,
    "original_subject": "Fixture",
    "body": "Text",
    "original_from": ["from@example.invalid"],
    "original_message_id": "<parent@example.invalid>",
}


class Tools:
    def __init__(self):
        self.methods = {}

    def tool(self, **kwargs):
        def register(method):
            self.methods[method.__name__] = method, kwargs["annotations"]
            return method

        return register


@pytest.fixture(autouse=True)
def private_draft_state(monkeypatch, tmp_path):
    monkeypatch.setenv("REPLY_DRAFT_STATE_DB", str(tmp_path / "drafts.sqlite3"))


@pytest.fixture
def fixture(monkeypatch):
    captured = []

    def store(folder, payload):
        captured.append(
            (folder, BytesParser(policy=policy.default).parsebytes(payload))
        )
        return {"status": "saved", "uid": "9"}

    monkeypatch.setattr(draft_tools, "append_message", store)
    server = Tools()
    draft_tools.register_draft_tools(
        server,
        {
            "default_identity": "fixture",
            "identities": {
                "fixture": {"name": "Fixture", "email": "sender@example.invalid"},
                "other": {"name": "Other", "email": "alternate@example.invalid"},
            },
        },
    )
    return captured, server.methods


def test_reply_target_and_thread_headers(fixture):
    captured, methods = fixture
    reply, annotations = methods["create_reply_draft"]
    result = reply(
        request_id=REQUEST_ID,
        original_subject="A fixture",
        body="Synthetic reply.",
        original_from=["Original <original@example.invalid>"],
        reply_to=["Replies <reply@example.invalid>"],
        original_message_id="<parent@example.invalid>",
        references=["<root@example.invalid>\r\n <parent@example.invalid>"],
        identity="other",
    )
    folder, msg = captured[0]
    assert folder == "drafts"
    annotation_fields = annotations.model_dump(by_alias=True)
    assert (
        annotation_fields["readOnlyHint"] is False
        and annotation_fields["idempotentHint"] is True
    )
    assert msg["From"].addresses[0].addr_spec == "alternate@example.invalid"
    assert msg["To"].addresses[0].addr_spec == "reply@example.invalid"
    assert msg["Subject"] == "Re: A fixture"
    assert msg["In-Reply-To"] == "<parent@example.invalid>"
    assert msg["References"] == "<root@example.invalid> <parent@example.invalid>"
    assert msg["Message-ID"] != msg["In-Reply-To"]
    assert msg["Cc"] is msg["Bcc"] is None
    assert result["sent"] is False and result["status"] == "saved"
    assert result["to"] == ["reply@example.invalid"]
    assert result["recipient_source"] == "reply-to"


def test_reply_without_reply_to_uses_from_and_preserves_reply_prefix(fixture):
    captured, methods = fixture
    reply, _ = methods["create_reply_draft"]
    result = reply(
        request_id=REQUEST_ID,
        original_subject="re: Fixture",
        body="Text",
        original_from=["origin@example.invalid"],
        original_message_id="<item@example.invalid>",
    )
    assert result["recipient_source"] == "from"
    assert result["from"] == "sender@example.invalid"
    assert captured[0][1]["Subject"] == "re: Fixture"
    assert captured[0][1]["References"] == "<item@example.invalid>"


@pytest.mark.parametrize(
    "bad_args",
    [
        {"reply_to": ["broken"]},
        {"reply_to": ["ok@example.invalid\r\nBcc: other@example.invalid"]},
        {"original_from": ["A <a@example.invalid>, b@example.invalid"]},
        {"original_message_id": "<one@example.invalid> <two@example.invalid>"},
        {"references": ["<one@example.invalid>\nInjected: xxx"]},
        {"original_subject": "Fixture\r\nBcc: other@example.invalid"},
        {"identity": "unconfigured"},
        {"request_id": "not-a-uuid"},
    ],
)
def test_bad_inputs_never_reach_imap(fixture, bad_args):
    captured, methods = fixture
    reply, _ = methods["create_reply_draft"]
    with pytest.raises(ValueError):
        reply(**{**REPLY, **bad_args})
    assert captured == []


def test_existing_draft_remains_unthreaded(fixture):
    captured, methods = fixture
    draft, _ = methods["create_draft"]
    result = draft(
        subject="Original",
        body="Text with recipient",
        to=["to@example.invalid"],
        bcc=["bcc@example.invalid"],
    )
    msg = captured[0][1]
    assert msg["Bcc"].addresses[0].addr_spec == "bcc@example.invalid"
    assert msg["In-Reply-To"] is msg["References"] is None
    assert result["sent"] is False


def test_unknown_imap_append_outcome_is_returned_without_retry(fixture, monkeypatch):
    _, methods = fixture
    calls = []

    def store(folder, _payload):
        calls.append(folder)
        return {"status": "save_unknown"}

    monkeypatch.setattr(draft_tools, "append_message", store)
    result = methods["create_reply_draft"][0](**REPLY)
    assert result["status"] == "save_unknown" and result["sent"] is False
    assert calls == ["drafts"]


def test_fastmcp_exposes_separate_tools_and_reaches_draft_append(monkeypatch):
    import asyncio

    from mcp.server.fastmcp import FastMCP

    app = FastMCP("Sender fixture")
    captured = []
    config = {
        "default_identity": "fixture",
        "identities": {
            "fixture": {"name": "Fixture", "email": "sender@example.invalid"},
            "shop": {"name": "Shop", "email": "shop@example.invalid"},
        },
    }

    def store(folder, payload):
        captured.append((folder, payload))
        return {"status": "saved"}

    monkeypatch.setattr(draft_tools, "append_message", store)
    draft_tools.register_draft_tools(app, config)

    async def run():
        tools = {tool.name: tool for tool in await app.list_tools()}
        assert set(tools) == {
            "create_draft",
            "create_reply_draft",
            "get_reply_draft_status",
            "preview_reply_all",
            "suggest_reply_identity",
        }
        assert "request_id" in tools["create_reply_draft"].inputSchema["required"]
        assert tools["get_reply_draft_status"].annotations.readOnlyHint is True
        content = await app.call_tool(
            "suggest_reply_identity",
            {"original_to": ["Shop <SHOP@example.invalid>"]},
        )
        suggestion = json.loads(content[0].text)
        assert suggestion["identity"] == "shop"
        assert not captured
        await app.call_tool("create_reply_draft", {**REPLY, "identity": suggestion["identity"]})

    asyncio.run(run())
    assert len(captured) == 1
    assert captured[0][0] == "drafts"
    assert b"In-Reply-To: <parent@example.invalid>" in captured[0][1]
    assert b"From: Shop <shop@example.invalid>" in captured[0][1]


def test_saved_result_replays_across_tool_registrations(fixture):
    captured, methods = fixture
    saved = methods["create_reply_draft"][0](**REPLY)

    server = Tools()
    draft_tools.register_draft_tools(
        server,
        {
            "default_identity": "fixture",
            "identities": {
                "fixture": {"name": "Fixture", "email": "sender@example.invalid"}
            },
        },
    )
    reply = server.methods["create_reply_draft"][0]
    status = server.methods["get_reply_draft_status"][0]
    assert reply(**REPLY) == status(REQUEST_ID) == saved
    assert saved["request_id"] == REQUEST_ID
    with pytest.raises(ValueError, match="different"):
        reply(**{**REPLY, "body": "Another reply"})
    assert len(captured) == 1


def test_concurrent_calls_only_append_once(fixture, monkeypatch):
    _, methods = fixture
    started, release = Event(), Event()
    calls = []

    def store(folder, _payload):
        calls.append(folder)
        started.set()
        assert release.wait(5)
        return {"status": "saved"}

    monkeypatch.setattr(draft_tools, "append_message", store)
    reply = methods["create_reply_draft"][0]
    with ThreadPoolExecutor(max_workers=2) as pool:
        first = pool.submit(reply, **REPLY)
        try:
            assert started.wait(5)
            pending = pool.submit(reply, **REPLY).result(timeout=5)
            assert pending["status"] == "save_unknown"
        finally:
            release.set()
        assert first.result(timeout=5)["status"] == "saved"
    assert calls == ["drafts"]


def test_status_recovers_a_draft_after_interrupted_append(fixture, monkeypatch):
    _, methods = fixture
    reply = methods["create_reply_draft"][0]
    status = methods["get_reply_draft_status"][0]
    appended = []

    def interrupted(folder, payload):
        assert folder == "drafts"
        appended.append(str(BytesParser(policy=policy.default).parsebytes(payload)["Message-ID"]))
        raise KeyboardInterrupt

    monkeypatch.setattr(draft_tools, "append_message", interrupted)
    monkeypatch.setattr(draft_tools, "find_draft", lambda message_id: None)
    assert status(REQUEST_ID)["status"] == "not_found"
    with pytest.raises(KeyboardInterrupt):
        reply(**REPLY)
    assert reply(**REPLY)["status"] == status(REQUEST_ID)["status"] == "save_unknown"

    def find(message_id):
        assert message_id == appended[0]
        return {"status": "saved", "uid": "24", "folder_type": "drafts"}

    monkeypatch.setattr(draft_tools, "find_draft", find)
    saved = status(REQUEST_ID)
    assert saved["status"] == "saved" and saved["uid"] == "24"
    assert saved["message_id"] == appended[0]
    monkeypatch.setattr(draft_tools, "find_draft", lambda message_id: None)
    assert reply(**REPLY) == status(REQUEST_ID) == saved
    assert len(appended) == 1


@pytest.mark.parametrize("outcome", ["not_saved", "rejected"])
def test_known_failure_is_recorded_without_a_second_append(fixture, monkeypatch, outcome):
    _, methods = fixture
    calls = []

    def store(folder, _payload):
        calls.append(folder)
        return {"status": outcome}

    def unexpected_lookup(_message_id):
        pytest.fail("Definitive outcomes do not require a mailbox lookup")

    monkeypatch.setattr(draft_tools, "append_message", store)
    monkeypatch.setattr(draft_tools, "find_draft", unexpected_lookup)
    reply = methods["create_reply_draft"][0]
    status = methods["get_reply_draft_status"][0]
    first = reply(**REPLY)
    assert first["status"] == outcome
    assert reply(**REPLY) == status(REQUEST_ID) == first
    assert calls == ["drafts"]


def test_status_preserves_positive_evidence_during_append_completion(fixture, monkeypatch):
    _, methods = fixture
    reply = methods["create_reply_draft"][0]
    status = methods["get_reply_draft_status"][0]
    appending, looking_up, release_append, release_lookup = (Event() for _ in range(4))

    def store(_folder, _payload):
        appending.set()
        assert release_append.wait(5)
        return {"status": "save_unknown", "error": "TimeoutError"}

    def find(_message_id):
        looking_up.set()
        assert release_lookup.wait(5)
        return {"status": "saved", "uid": "24"}

    monkeypatch.setattr(draft_tools, "append_message", store)
    monkeypatch.setattr(draft_tools, "find_draft", find)
    with ThreadPoolExecutor(max_workers=2) as pool:
        append_result = pool.submit(reply, **REPLY)
        try:
            assert appending.wait(5)
            lookup_result = pool.submit(status, REQUEST_ID)
            assert looking_up.wait(5)
            release_append.set()
            assert append_result.result(timeout=5)["status"] == "save_unknown"
        finally:
            release_append.set()
            release_lookup.set()
        assert lookup_result.result(timeout=5)["status"] == "saved"
    assert reply(**REPLY)["uid"] == "24"


def test_reply_includes_configured_text_signature_in_html_and_fingerprint(monkeypatch):
    captured = []
    config = {
        "default_identity": "fixture",
        "identities": {
            "fixture": {
                "name": "Fixture",
                "email": "sender@example.invalid",
                "signature": "Fixture & Co\n<Local>",
            }
        },
    }

    def store(folder, payload):
        captured.append(BytesParser(policy=policy.default).parsebytes(payload))
        return {"status": "saved"}

    monkeypatch.setattr(draft_tools, "append_message", store)
    server = Tools()
    draft_tools.register_draft_tools(server, config)
    reply, _ = server.methods["create_reply_draft"]
    args = {**REPLY, "body": "<html><body>Reply</body></html>", "body_format": "html"}
    first = reply(**args)
    assert reply(**args) == first
    assert captured[0].get_body().get_content().strip() == (
        "<html><body>Reply<div>-- <br>Fixture &amp; Co<br>&lt;Local&gt;</div></body></html>"
    )

    config["identities"]["fixture"]["signature"] = "Updated"
    with pytest.raises(ValueError, match="different"):
        reply(**args)
    assert len(captured) == 1
