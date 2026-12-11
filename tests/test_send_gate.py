import uuid

import pytest

import gate


def config(path, *, operator_approval=True, approval_for_all=True):
    return {
        "send_db": str(path),
        "default_identity": "main",
        "identities": {
            "main": {
                "email": "sender@example.invalid",
                "name": "Sender",
            }
        },
        "security": {
            "send_enabled": True,
            "operator_approval": operator_approval,
            "approval_for_all": approval_for_all,
            "approval_for_untrusted": False,
            "approval_for_bcc": True,
            "hourly_limit": 10,
            "daily_limit": 20,
            "max_recipients": 10,
            "approval_above": 3,
            "expiry_minutes": 30,
            "trusted_recipients": [],
        },
    }


def test_prepare_requires_exact_digest_approval_before_dispatch(tmp_path):
    settings = config(tmp_path / "audit.sqlite")
    request_id = str(uuid.uuid4())
    prepared = gate.prepare(settings, request_id, ["to@example.invalid"], "Subject", "Body")
    assert prepared["status"] == "awaiting_approval"

    digest, preview = gate.approval_preview(settings, request_id)
    assert preview["message"]["sign"] is False
    with pytest.raises(ValueError):
        gate.approve(settings, request_id, "0" * 64)
    gate.approve(settings, request_id, digest)

    calls = []
    result = gate.dispatch(settings, request_id, lambda **message: calls.append(message) or {"status": "accepted"})
    assert result["status"] == "accepted"
    assert len(calls) == 1
    assert gate.dispatch(settings, request_id, lambda **message: calls.append(message) or {})["replayed"] is True
    assert len(calls) == 1


def test_policy_change_after_approval_requires_new_approval(tmp_path):
    settings = config(tmp_path / "audit.sqlite", approval_for_all=False)
    request_id = str(uuid.uuid4())
    prepared = gate.prepare(settings, request_id, ["to@example.invalid"], "Subject", "Body")
    assert prepared["status"] == "ready"

    settings["security"]["approval_for_all"] = True
    result = gate.dispatch(settings, request_id, lambda **message: {"status": "accepted"})
    assert result["status"] == "awaiting_approval"


def test_signing_configuration_is_bound_to_prepared_request(tmp_path):
    settings = config(tmp_path / "audit.sqlite", approval_for_all=False)
    settings["identities"]["main"]["signing"] = {"enabled": True, "policy": "always", "certificate_file": "/private/cert.pem"}
    request_id = str(uuid.uuid4())
    prepared = gate.prepare(settings, request_id, ["to@example.invalid"], "Subject", "Body")
    assert prepared["status"] == "ready"
    assert prepared["preview"]["message"]["sign"] is True

    settings["identities"]["main"]["signing"]["certificate_file"] = "/private/rotated.pem"
    result = gate.dispatch(settings, request_id, lambda **message: {"status": "accepted"})
    assert result["status"] == "sender_configuration_changed"


def test_signature_is_in_prepared_message_digest(tmp_path):
    settings = config(tmp_path / "audit.sqlite", approval_for_all=False)
    settings["identities"]["main"]["signature"] = "Jordan"
    request_id = str(uuid.uuid4())
    prepared = gate.prepare(settings, request_id, ["to@example.invalid"], "Subject", "Body")
    assert prepared["preview"]["message"]["body"] == "Body\n\n-- \nJordan"


def test_operator_approval_false_disables_approval_but_keeps_limits(tmp_path):
    settings = config(tmp_path / "audit.sqlite", approval_for_all=False)
    settings["security"]["operator_approval"] = False
    settings["security"]["max_recipients"] = 1
    result = gate.prepare(settings, str(uuid.uuid4()), ["one@example.invalid"], "Subject", "Body")
    assert result["status"] == "ready"
    with pytest.raises(ValueError, match="Recipient limit exceeded"):
        gate.prepare(settings, str(uuid.uuid4()), ["one@example.invalid", "two@example.invalid"], "Subject", "Body")
