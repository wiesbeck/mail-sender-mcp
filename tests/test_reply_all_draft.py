import base64
from email import policy
from email.parser import BytesParser
from uuid import uuid4

import draft_tools
import pytest


CONFIG = {
    "default_identity": "primary",
    "identities": {
        "primary": {"name": "Primary", "email": "me@example.invalid"},
        "alias": {"name": "Alias", "email": "alias@example.invalid"},
    },
}
ORIGINAL = {
    "request_id": str(uuid4()),
    "original_subject": "Project update",
    "body": "Thanks.",
    "original_from": ["Sender <sender@example.invalid>"],
    "original_message_id": "<parent@example.invalid>",
    "references": ["<root@example.invalid>"],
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
        captured.append((folder, BytesParser(policy=policy.default).parsebytes(payload)))
        return {"status": "saved", "uid": "9"}

    monkeypatch.setattr(draft_tools, "append_message", store)
    server = Tools()
    draft_tools.register_draft_tools(server, CONFIG)
    return captured, server.methods


def test_preview_reply_all_is_read_only_and_resolves_order_dedup_and_own_addresses(fixture):
    captured, methods = fixture
    preview, annotations = methods["preview_reply_all"]

    result = preview(
        original_from=["Sender <Sender@Example.invalid>"],
        original_to=[
            "Me <ME@example.invalid>, First <first@example.invalid>, sender@example.invalid"
        ],
        original_cc=[
            "Alias <ALIAS@example.invalid>, First <FIRST@example.invalid>, Second <second@example.invalid>"
        ],
        reply_to=["Replies <REPLIES@example.invalid>"],
    )

    assert result["to"] == ["REPLIES@example.invalid", "first@example.invalid", "sender@example.invalid"]
    assert result["cc"] == ["second@example.invalid"]
    assert result.get("recipient_source") == "reply-to"
    assert annotations.readOnlyHint is True
    assert captured == []


@pytest.mark.parametrize(
    ("reply_to", "original_from", "original_to", "original_cc", "expected_to", "expected_cc", "source"),
    [
        (
            None,
            ["Sender <sender@example.invalid>"],
            ["To <to@example.invalid>"],
            ["Cc <cc@example.invalid>"],
            ["sender@example.invalid", "to@example.invalid"],
            ["cc@example.invalid"],
            "from",
        ),
        (
            ["Replies <reply@example.invalid>"],
            ["sender@example.invalid"],
            ["to@example.invalid"],
            None,
            ["reply@example.invalid", "to@example.invalid"],
            [],
            "reply-to",
        ),
    ],
)
def test_preview_reply_all_uses_reply_target_then_original_to_and_cc(
    fixture, reply_to, original_from, original_to, original_cc,
    expected_to, expected_cc, source,
):
    _, methods = fixture
    preview = methods["preview_reply_all"][0]
    result = preview(
        original_from=original_from,
        original_to=original_to,
        original_cc=original_cc,
        reply_to=reply_to,
    )
    assert result["to"] == expected_to
    assert result["cc"] == expected_cc
    assert result["recipient_source"] == source


@pytest.mark.parametrize(
    "headers",
    [
        {"original_from": ["me@example.invalid"], "original_to": None, "original_cc": None},
        {
            "original_from": ["me@example.invalid"],
            "original_to": ["ME@example.invalid", "alias@example.invalid"],
            "original_cc": ["ALIAS@example.invalid"],
        },
    ],
)
def test_preview_reply_all_fails_when_no_external_recipient_remains(fixture, headers):
    _, methods = fixture
    with pytest.raises(ValueError):
        methods["preview_reply_all"][0](**headers)


def test_preview_reply_all_supports_cc_only_original_recipients(fixture):
    _, methods = fixture
    result = methods["preview_reply_all"][0](
        original_from=["sender@example.invalid"],
        original_cc=["Copy <copy@example.invalid>"],
    )
    assert result["to"] == ["sender@example.invalid"]
    assert result["cc"] == ["copy@example.invalid"]


def test_reply_all_draft_sets_to_and_cc_preserves_thread_and_attachment(fixture):
    captured, methods = fixture
    create, _ = methods["create_reply_draft"]
    attachment = draft_tools.ReplyAttachment(
        filename="note.txt",
        content_type="text/plain",
        base64_data=base64.b64encode(b"attached").decode("ascii"),
    )
    result = create(
        **ORIGINAL,
        reply_all=True,
        original_to=["To <to@example.invalid>"],
        original_cc=["Cc <cc@example.invalid>"],
        attachments=[attachment],
    )

    folder, message = captured[0]
    assert folder == "drafts"
    assert [a.addr_spec for a in message["To"].addresses] == [
        "sender@example.invalid", "to@example.invalid"
    ]
    assert [a.addr_spec for a in message["Cc"].addresses] == ["cc@example.invalid"]
    assert message["Bcc"] is None
    assert message["In-Reply-To"] == "<parent@example.invalid>"
    assert message["References"] == "<root@example.invalid> <parent@example.invalid>"
    part = next(message.iter_attachments())
    assert part.get_filename() == "note.txt"
    assert part.get_payload(decode=True) == b"attached"
    assert result["to"] == ["sender@example.invalid", "to@example.invalid"]
    assert result["cc"] == ["cc@example.invalid"]
    assert result["sent"] is False


def test_reply_all_cc_is_present_when_empty_and_changes_uuid_fingerprint(fixture):
    captured, methods = fixture
    create, _ = methods["create_reply_draft"]
    args = {
        **ORIGINAL,
        "reply_all": True,
        "original_to": ["to@example.invalid"],
        "original_cc": [],
    }
    first = create(**args)
    assert captured[0][1]["Cc"] is None
    assert first["cc"] == []
    assert create(**args) == first
    with pytest.raises(ValueError, match="different"):
        create(**{**args, "original_cc": ["new@example.invalid"]})
    assert len(captured) == 1
