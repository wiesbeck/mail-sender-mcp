import hashlib
import sqlite3
import uuid
from datetime import datetime, timedelta, timezone
from email import policy
from email.message import EmailMessage
from email.parser import BytesParser

import pytest
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from cryptography.hazmat.primitives.serialization import pkcs12
from cryptography.x509.oid import ExtendedKeyUsageOID, NameOID

import gate
import mailer
from forward_message import inspect_source
from inbox import InboxError

FRIEND = "friend@example.invalid"
PDF = b"%PDF-1.7\r\n\x00\xff"


def original():
    msg = EmailMessage(policy=policy.SMTP)
    msg["From"] = "Adler <info@adler.example.invalid>"
    msg["To"] = "sender@example.invalid"
    msg["Subject"] = "Reservierung"
    msg["Date"] = "Sun, 27 Dec 2026 19:42:00 +0100"
    msg.set_content("EINDEUTIGER-AUSZUG Tisch für zwei")
    msg.add_alternative("<p>EINDEUTIGER-AUSZUG Tisch für zwei</p>", subtype="html")
    msg.add_attachment(PDF, maintype="application", subtype="pdf", filename="karte.pdf")
    return msg.as_bytes()


SOURCE = original()


@pytest.fixture
def config(tmp_path):
    password = tmp_path / "password"
    password.write_text("secret\n")
    return {
        "send_db": str(tmp_path / "audit.sqlite"),
        "default_identity": "main",
        "identities": {"main": {"email": "sender@example.invalid", "name": "Sender"}},
        "smtp": {"host": "smtp.example.invalid", "port": 465, "username": "sender", "password_file": str(password)},
        "imap": {"folders": {"sent": "Sent"}},
        "forwarding": {"folder": "INBOX", "max_age_hours": 24},
        "security": {
            "send_enabled": True, "operator_approval": True, "approval_for_all": False,
            "approval_for_untrusted": True, "approval_for_bcc": True, "hourly_limit": 10,
            "daily_limit": 20, "max_recipients": 10, "approval_above": 3, "expiry_minutes": 30,
            "trusted_recipients": [FRIEND],
        },
    }


class FakeSMTP:
    def __init__(self):
        self.sent = []

    def login(self, username, password):
        return 235, b"ok"

    def sendmail(self, sender, recipients, message):
        self.sent.append((recipients, message))
        return {}

    def close(self):
        pass


@pytest.fixture
def transport(monkeypatch):
    smtp = FakeSMTP()
    smtp.archived = []
    smtp.connections = 0
    smtp.fetches = []
    smtp.source = SOURCE

    def connection(_settings):
        smtp.connections += 1
        return smtp

    def fetch(_config, message_ref, **options):
        smtp.fetches.append((message_ref, options))
        if isinstance(smtp.source, Exception):
            raise smtp.source
        return smtp.source

    monkeypatch.setattr(mailer, "_smtp_connection", connection)
    monkeypatch.setattr(mailer, "fetch_message", fetch)
    monkeypatch.setattr(mailer, "append_message", lambda _folder, data, config: smtp.archived.append(data) or {"status": "saved"})
    return smtp


def prepare(config, request_id, to=(FRIEND,), cc=None, sha256=None):
    details = inspect_source(SOURCE)
    excerpt = details.pop("excerpt")
    return gate.prepare(
        config, request_id, list(to), "Fwd: Reservierung", "Unser Tisch", cc,
        forward={"message_ref": "777:5", "sha256": sha256 or hashlib.sha256(SOURCE).hexdigest(), **details},
        excerpt=excerpt,
    )


def send(config, request_id):
    return gate.dispatch(config, request_id, lambda **payload: mailer.send_message(config=config, **payload))


def test_normal_payload_is_unchanged(config):
    result = gate.prepare(config, "56f816ac-005e-4895-96b4-be772abc10f5", [FRIEND], "Betreff", "Text", ["cc@example.invalid"])
    # Computed with the released v0.1.0 code.
    assert result["sha256"] == "e9a69dc556524696b03a04471317da6dec1d25a9b6130698a92d556decd22bd1"
    assert set(result["preview"]) == {"sender", "message"}
    assert set(result["preview"]["message"]) == {"to", "cc", "bcc", "subject", "body", "identity", "body_format", "sign"}


def test_trusted_recipient_is_ready(config):
    assert prepare(config, str(uuid.uuid4()))["status"] == "ready"


@pytest.mark.parametrize("recipients", [
    {"to": ["unknown@example.invalid"]},
    {"cc": ["unknown@example.invalid"]},
])
def test_unknown_recipient_in_to_or_cc_waits(config, transport, recipients):
    request_id = str(uuid.uuid4())
    assert prepare(config, request_id, **recipients)["status"] == "awaiting_approval"
    assert send(config, request_id)["status"] == "awaiting_approval"
    assert transport.connections == 0 and transport.fetches == []


def test_operator_preview_shows_source(config):
    request_id = str(uuid.uuid4())
    prepare(config, request_id, to=["unknown@example.invalid"])
    _, preview = gate.approval_preview(config, request_id)
    assert "EINDEUTIGER-AUSZUG" in preview["excerpt"]["text"]
    assert preview["message"]["forward"]["original"]["from"] == "Adler <info@adler.example.invalid>"
    assert preview["message"]["forward"]["attachments"][0]["filename"] == "karte.pdf"


def test_excerpt_is_not_stored_permanently(config, transport):
    def stored():
        with sqlite3.connect(config["send_db"]) as db:
            return "\n".join(db.iterdump())

    request_id = str(uuid.uuid4())
    prepare(config, request_id)
    assert "EINDEUTIGER-AUSZUG" in stored()
    assert send(config, request_id)["status"] == "accepted"
    assert "EINDEUTIGER-AUSZUG" not in stored()
    assert "Unser Tisch" not in stored()


def test_changed_reference_conflicts(config):
    request_id = str(uuid.uuid4())
    prepare(config, request_id)
    assert prepare(config, request_id)["status"] == "ready"
    assert prepare(config, request_id, sha256="0" * 64)["status"] == "idempotency_conflict"


def test_forward_is_sent_and_archived(config, transport):
    request_id = str(uuid.uuid4())
    prepare(config, request_id)
    result = send(config, request_id)
    assert result["status"] == "accepted" and result["saved_to_sent"] is True
    assert transport.fetches == [("777:5", {"check_age": False})]
    recipients, wire = transport.sent[0]
    assert recipients == [FRIEND]
    assert transport.archived == [wire]
    sent = BytesParser(policy=policy.default).parsebytes(wire)
    assert sent["From"].addresses[0].addr_spec == "sender@example.invalid"
    assert sent["Subject"] == "Fwd: Reservierung"
    for kind in ("plain", "html"):
        content = sent.get_body((kind,)).get_content()
        assert content.index("Unser Tisch") < content.index("Weitergeleitete Nachricht") < content.index("Tisch für zwei")
    assert [item.get_payload(decode=True) for item in sent.iter_attachments()] == [PDF]
    assert send(config, request_id)["replayed"] is True
    assert len(transport.sent) == 1


@pytest.mark.parametrize("source, reason", [
    (SOURCE + b"x", "source_changed"),
    (InboxError("source_unavailable"), "source_unavailable"),
])
def test_changed_or_missing_source_is_not_sent(config, transport, source, reason):
    request_id = str(uuid.uuid4())
    prepare(config, request_id)
    transport.source = source
    result = send(config, request_id)
    assert (result["status"], result["error"]) == ("not_sent", reason)
    assert transport.connections == 0 and transport.archived == []


def test_forward_with_smime(config, transport, tmp_path):
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "Synthetic Sender")])
    now = datetime.now(timezone.utc)
    cert = (
        x509.CertificateBuilder().subject_name(name).issuer_name(name).public_key(key.public_key())
        .serial_number(x509.random_serial_number()).not_valid_before(now - timedelta(minutes=1))
        .not_valid_after(now + timedelta(days=30))
        .add_extension(x509.BasicConstraints(ca=True, path_length=None), critical=True)
        .add_extension(x509.SubjectAlternativeName([x509.RFC822Name("sender@example.invalid")]), critical=False)
        .add_extension(x509.ExtendedKeyUsage([ExtendedKeyUsageOID.EMAIL_PROTECTION]), critical=False)
        .sign(key, hashes.SHA256())
    )
    files = {name: tmp_path / name for name in ("sender.p12", "p12-password", "trust.pem")}
    files["sender.p12"].write_bytes(
        pkcs12.serialize_key_and_certificates(b"sender", key, cert, None, serialization.BestAvailableEncryption(b"pass"))
    )
    files["p12-password"].write_text("pass\n")
    files["trust.pem"].write_bytes(cert.public_bytes(serialization.Encoding.PEM))
    config["identities"]["main"]["signing"] = {
        "enabled": True, "policy": "always", "certificate_file": str(files["sender.p12"]),
        "password_file": str(files["p12-password"]), "trust_bundle_file": str(files["trust.pem"]),
    }

    request_id = str(uuid.uuid4())
    prepare(config, request_id)
    result = send(config, request_id)  # sign_email verifies the wire format with OpenSSL.

    assert result["status"] == "accepted" and result["signed"] is True
    sent = BytesParser(policy=policy.default).parsebytes(transport.sent[0][1])
    assert sent.get_content_type() == "multipart/signed"
    content, signature = sent.iter_parts()
    assert [item.get_filename() for item in content.iter_attachments()] == ["karte.pdf"]
    assert signature.get_filename() == "smime.p7s"
