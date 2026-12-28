import hashlib
from uuid import uuid4

import pytest

import gate


@pytest.fixture
def config(tmp_path):
    return {
        "send_db": str(tmp_path / "audit.sqlite"), "default_identity": "me",
        "identities": {"me": {"name": "Me", "email": "me@example.invalid"}},
        "security": {"send_enabled": True, "hourly_limit": 5, "daily_limit": 5, "max_recipients": 5,
                     "approval_above": 3, "expiry_minutes": 60},
    }


def _prepare(config):
    rid = str(uuid4())
    return rid, gate.prepare(config, rid, ["you@example.invalid"], "Subject", "Body")["sha256"]


def test_rejected_message_can_never_be_sent(config):
    rid, digest = _prepare(config)
    gate.approve(config, rid, digest)
    assert gate.reject(config, rid, digest)["status"] == "rejected"
    sent = []
    assert gate.dispatch(config, rid, lambda **payload: sent.append(payload))["status"] == "rejected"
    assert gate.prepare(config, rid, ["you@example.invalid"], "Subject", "Body")["status"] == "rejected"
    assert sent == [] and gate.list_pending(config) == []
    with pytest.raises(ValueError):
        gate.approve(config, rid, digest)


def test_reject_requires_the_displayed_content(config):
    rid, _ = _prepare(config)
    with pytest.raises(ValueError):
        gate.reject(config, rid, hashlib.sha256(b"other").hexdigest())
    assert gate.list_pending(config)[0]["status"] == "awaiting_approval"


def test_list_shows_content_state_and_reasons(config):
    rid, digest = _prepare(config)
    entry = gate.list_pending(config)[0]
    assert entry["request_id"] == rid and entry["payload"]["message"]["subject"] == "Subject"
    assert "untrusted_recipient" in entry["risk_reasons"]
    gate.approve(config, rid, digest)
    assert gate.list_pending(config)[0]["status"] == "ready"
    config["security"]["max_recipients"] = 1
    config["security"]["approval_above"] = 1
    assert gate.list_pending(config)[0]["risk_reasons"]


def test_list_shows_that_a_policy_change_needs_a_new_approval(config):
    rid, digest = _prepare(config)
    gate.approve(config, rid, digest)
    config["security"]["hourly_limit"] = 4
    assert gate.list_pending(config)[0]["status"] == "awaiting_approval"
    gate.approve(config, rid, digest)
    assert gate.list_pending(config)[0]["status"] == "ready"
    assert gate.dispatch(config, rid, lambda **payload: {"status": "accepted"})["status"] == "accepted"


def test_list_follows_a_changed_trust_list(config):
    config["security"].update(approval_for_all=False, trusted_recipients=["you@example.invalid"])
    _prepare(config)
    assert gate.list_pending(config)[0]["status"] == "ready"
    config["security"]["trusted_recipients"] = []
    assert gate.list_pending(config)[0]["status"] == "awaiting_approval"
