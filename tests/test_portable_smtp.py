import email
import ssl
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from cryptography.hazmat.primitives.serialization import pkcs12
from cryptography.x509.oid import ExtendedKeyUsageOID, NameOID

sys.path.insert(0, str(Path(__file__).parents[1] / "app"))

import mailer
import signing


class FakeSMTP:
    def __init__(self, *args, **kwargs):
        self.args = args
        self.kwargs = kwargs
        self.extensions = {"starttls": ""}
        self.sent = None
        self.logged_in = False
        self.closed = False

    def ehlo(self): return 250, b"ok"
    def has_extn(self, name): return name in self.extensions
    def starttls(self, context): self.tls_context = context; return 220, b"ready"
    def login(self, username, password): self.logged_in = True; return 235, b"ok"
    def sendmail(self, sender, recipients, message):
        self.sent = (sender, recipients, message)
        return {}
    def quit(self): self.closed = True; return 221, b"bye"
    def close(self): self.closed = True


def test_starttls_delivery_uses_envelope_bcc_but_archive_header(monkeypatch, tmp_path):
    password = tmp_path / "smtp-password"
    password.write_text("secret\n")
    fake = FakeSMTP()
    monkeypatch.setattr(mailer.smtplib, "SMTP", lambda *a, **k: fake)
    stored = {}
    monkeypatch.setattr(mailer, "append_message", lambda folder, data, config: stored.update(folder=folder, data=data, config=config) or {"status": "saved"})
    config = {
        "default_identity": "work",
        "identities": {"work": {"name": "Work", "email": "sender@example.test"}},
        "smtp": {"host": "smtp.example.test", "port": 587, "username": "sender", "password_file": str(password), "tls_mode": "starttls", "archive_bcc_header": True},
        "imap": {"folders": {"sent": "Sent"}},
    }
    result = mailer.send_message(config, ["to@example.test"], "Subject", "Body", bcc=["hidden@example.test"])
    assert result["status"] == "accepted"
    assert fake.logged_in and fake.closed
    assert fake.sent[1] == ["to@example.test", "hidden@example.test"]
    sent_headers = email.message_from_bytes(fake.sent[2])
    archive_headers = email.message_from_bytes(stored["data"])
    assert "Bcc" not in sent_headers
    assert archive_headers["Bcc"] == "hidden@example.test"
    assert stored["config"] is config["imap"]


def test_starttls_rejects_server_without_starttls_before_login(monkeypatch, tmp_path):
    password = tmp_path / "smtp-password"
    password.write_text("secret")
    fake = FakeSMTP()
    fake.extensions = {}
    monkeypatch.setattr(mailer.smtplib, "SMTP", lambda *a, **k: fake)
    config = {"smtp": {"host": "smtp.example.test", "port": 587, "username": "u", "password_file": str(password), "tls_mode": "starttls"}}
    try:
        mailer.check_smtp(config)
    except ssl.SSLError:
        pass
    else:
        raise AssertionError("STARTTLS downgrade must be rejected")
    assert not fake.logged_in
    assert fake.closed


def test_synthetic_smime_signer_is_loaded_and_chain_verified(tmp_path):
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "Synthetic Sender")])
    now = datetime.now(timezone.utc)
    cert = (x509.CertificateBuilder().subject_name(name).issuer_name(name).public_key(key.public_key())
            .serial_number(x509.random_serial_number()).not_valid_before(now - timedelta(minutes=1))
            .not_valid_after(now + timedelta(days=30)).add_extension(x509.BasicConstraints(ca=True, path_length=None), critical=True)
            .add_extension(x509.SubjectAlternativeName([x509.RFC822Name("sender@example.test")]), critical=False)
            .add_extension(x509.ExtendedKeyUsage([ExtendedKeyUsageOID.EMAIL_PROTECTION]), critical=False)
            .sign(key, hashes.SHA256()))
    p12 = tmp_path / "sender.p12"
    password_file = tmp_path / "p12-password"
    trust = tmp_path / "trust.pem"
    p12.write_bytes(pkcs12.serialize_key_and_certificates(b"sender", key, cert, None, serialization.BestAvailableEncryption(b"pass")))
    password_file.write_text("pass\n")
    trust.write_bytes(cert.public_bytes(serialization.Encoding.PEM))
    settings = {"certificate_file": str(p12), "password_file": str(password_file), "trust_bundle_file": str(trust)}
    loaded_key, loaded_cert, chain = signing.load_signer("sender@example.test", settings)
    assert loaded_cert.fingerprint(hashes.SHA256()) == cert.fingerprint(hashes.SHA256())
    assert loaded_key.public_key().public_numbers() == key.public_key().public_numbers()
    assert chain == []
    from email.message import EmailMessage
    from email import policy
    msg = EmailMessage(policy=policy.SMTP)
    msg["From"] = "sender@example.test"
    msg["To"] = "recipient@example.test"
    msg.set_content("synthetic signing check")
    signed = signing.sign_email(msg, "sender@example.test", settings)
    assert b"multipart/signed" in signed


def test_configured_smime_error_cannot_fall_back_to_unsigned_smtp(monkeypatch, tmp_path):
    def no_connection(*args, **kwargs):
        raise AssertionError("Certificate failure must occur before SMTP")

    monkeypatch.setattr(mailer, "_smtp_connection", no_connection)
    config = {
        "default_identity": "work",
        "identities": {
            "work": {
                "name": "Work",
                "email": "sender@example.test",
                "signing": {
                    "enabled": True,
                    "policy": "always",
                    "certificate_file": str(tmp_path / "missing.p12"),
                    "password_file": str(tmp_path / "missing-password"),
                },
            }
        },
        "smtp": {},
    }
    result = mailer.send_message(config, ["to@example.test"], "Subject", "Body", sign=True)
    assert result["status"] == "not_sent"
    assert result["error"] == "FileNotFoundError"
    assert result["signed"] is False
