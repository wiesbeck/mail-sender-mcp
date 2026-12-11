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


def register_identity_tool(monkeypatch):
    def no_imap(*_args, **_kwargs):
        raise AssertionError("identity suggestions must not access IMAP")

    monkeypatch.setattr(draft_tools, "append_message", no_imap)
    monkeypatch.setattr(draft_tools, "find_draft", no_imap)
    server = Tools()
    draft_tools.register_draft_tools(
        server,
        {
            "default_identity": "private",
            "identities": {
                "private": {"name": "Private", "email": "private-test@example.invalid"},
                "work": {"name": "Work", "email": "work@example.invalid"},
                "other": {"name": "Other", "email": "sender@example.invalid"},
                "shop": {"name": "Shop", "email": "shop@example.invalid"},
            },
        },
    )
    return server.methods["suggest_reply_identity"]


def test_suggest_reply_identity_matches_to_case_insensitively_and_deduplicates(monkeypatch):
    suggest, annotations = register_identity_tool(monkeypatch)

    result = suggest(
        original_to=["Private <PRIVATE-TEST@EXAMPLE.INVALID>", "private-test@example.invalid"],
        original_cc=[],
    )

    assert result == {
        "status": "suggested",
        "identity": "private",
        "candidates": [
            {"identity": "private", "email": "private-test@example.invalid"}
        ],
    }
    assert annotations.model_dump(by_alias=True)["readOnlyHint"] is True


def test_suggest_reply_identity_matches_cc_without_normalizing_plus_address(monkeypatch):
    suggest, _ = register_identity_tool(monkeypatch)

    result = suggest(
        original_to=["private-test+reply@example.invalid"],
        original_cc=["WORK@EXAMPLE.INVALID", "work@example.invalid"],
    )

    assert result == {
        "status": "suggested",
        "identity": "work",
        "candidates": [{"identity": "work", "email": "work@example.invalid"}],
    }


def test_suggest_reply_identity_returns_no_match_without_default_fallback(monkeypatch):
    suggest, _ = register_identity_tool(monkeypatch)

    result = suggest(original_to=["private-test+reply@example.invalid"])

    assert result == {"status": "no_match", "identity": None, "candidates": []}


def test_suggest_reply_identity_returns_ambiguous_for_multiple_configured_matches(monkeypatch):
    suggest, _ = register_identity_tool(monkeypatch)

    result = suggest(
        original_to=["PRIVATE-TEST@EXAMPLE.INVALID"],
        original_cc=["work@example.invalid"],
    )

    assert result == {
        "status": "ambiguous",
        "identity": None,
        "candidates": [
            {"identity": "private", "email": "private-test@example.invalid"},
            {"identity": "work", "email": "work@example.invalid"},
        ],
    }


def test_suggest_reply_identity_reads_addresses_inside_to_groups(monkeypatch):
    suggest, _ = register_identity_tool(monkeypatch)

    result = suggest(
        original_to=["Team: Shop <shop@example.invalid>;", "undisclosed-recipients:;"],
    )

    assert result == {
        "status": "suggested",
        "identity": "shop",
        "candidates": [{"identity": "shop", "email": "shop@example.invalid"}],
    }
    assert suggest(original_to=["undisclosed-recipients:;"]) == {
        "status": "no_match",
        "identity": None,
        "candidates": [],
    }


def test_suggest_reply_identity_rejects_malformed_or_injected_headers(monkeypatch):
    import pytest

    suggest, _ = register_identity_tool(monkeypatch)

    with pytest.raises(ValueError):
        suggest(original_to=["private-test@example.invalid\nBcc: other@example.invalid"])
