from pathlib import Path

import pytest
import yaml
from pydantic import ValidationError

from container_config import ContainerSettings
from container_server import send_config


def settings(**overrides):
    return ContainerSettings.model_validate({
        "version": 1,
        "mode": "send",
        "default_identity": "main",
        "identities": {"main": {"name": "Sender", "email": "sender@example.invalid"}},
        "imap": {
            "host": "imap.example.invalid",
            "username": "sender",
            "password_file": "/private/imap",
            "folders": {"drafts": "Drafts", "sent": "Sent"},
        },
        "smtp": {"host": "smtp.example.invalid", "username": "sender", "password_file": "/private/smtp"},
        "access": {"direct_token_file": "/private/token"},
        **overrides,
    })


def test_forwarding_is_absent_by_default():
    assert "forwarding" not in send_config(settings())


def test_forwarding_defaults():
    assert send_config(settings(forwarding={}))["forwarding"] == {"folder": "INBOX", "max_age_hours": 24}


@pytest.mark.parametrize("hours", [0, 169])
def test_forwarding_rejects_age_out_of_range(hours):
    with pytest.raises(ValidationError, match="max_age_hours"):
        settings(forwarding={"max_age_hours": hours})


def test_forwarding_rejects_empty_folder():
    with pytest.raises(ValidationError, match="folder"):
        settings(forwarding={"folder": ""})


@pytest.mark.parametrize("unsafe", [
    {"mode": "drafts"},
    {"security": {"operator_approval": False}},
    {"security": {"approval_for_untrusted": False}},
])
def test_forwarding_requires_send_mode_and_approval_for_unknown_recipients(unsafe):
    with pytest.raises(ValidationError, match="Forwarding requires"):
        settings(forwarding={}, **unsafe)


def test_send_example_is_valid():
    example = (Path(__file__).parents[1] / "config.send.example.yaml").read_text(encoding="utf-8")
    example = example.replace("direct_token_file: null", "direct_token_file: /private/token")
    assert ContainerSettings.model_validate(yaml.safe_load(example)).forwarding is None

    enabled = example.replace("# forwarding:", "forwarding:")
    enabled = enabled.replace("#   folder: INBOX", "  folder: INBOX").replace("#   max_age_hours:", "  max_age_hours:")
    forwarding = ContainerSettings.model_validate(yaml.safe_load(enabled)).forwarding
    assert forwarding is not None and forwarding.model_dump() == {"folder": "INBOX", "max_age_hours": 24}
