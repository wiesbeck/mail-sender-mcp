from email import policy
from email.parser import BytesParser

import draft_tools
import pytest


class Tools:
    def __init__(self):
        self.methods = {}

    def tool(self, **kwargs):
        def register(method):
            self.methods[method.__name__] = method, kwargs["annotations"]
            return method

        return register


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
        and annotation_fields["idempotentHint"] is False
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
    ],
)
def test_bad_inputs_never_reach_imap(fixture, bad_args):
    captured, methods = fixture
    reply, _ = methods["create_reply_draft"]
    kwargs = {
        "original_subject": "Fixture",
        "body": "Text",
        "original_from": ["from@example.invalid"],
        "original_message_id": "<parent@example.invalid>",
    }
    with pytest.raises(ValueError):
        reply(**{**kwargs, **bad_args})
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
    result = methods["create_reply_draft"][0](
        original_subject="Fixture",
        body="Text",
        original_from=["from@example.invalid"],
        original_message_id="<parent@example.invalid>",
    )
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
            "fixture": {"name": "Fixture", "email": "sender@example.invalid"}
        },
    }

    def store(folder, payload):
        captured.append((folder, payload))
        return {"status": "saved"}

    monkeypatch.setattr(draft_tools, "append_message", store)
    draft_tools.register_draft_tools(app, config)

    async def run():
        tools = {tool.name: tool for tool in await app.list_tools()}
        assert set(tools) == {"create_draft", "create_reply_draft"}
        await app.call_tool(
            "create_reply_draft",
            {
                "original_subject": "Fixture",
                "body": "Text",
                "original_from": ["from@example.invalid"],
                "original_message_id": "<parent@example.invalid>",
            },
        )

    asyncio.run(run())
    assert len(captured) == 1
    assert captured[0][0] == "drafts"
    assert b"In-Reply-To: <parent@example.invalid>" in captured[0][1]
