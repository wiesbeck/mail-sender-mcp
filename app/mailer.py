"""SMTP delivery with explicit TLS and append-only sent-folder storage."""

import hashlib
import ssl
import smtplib
from email import policy
from email.headerregistry import Address
from email.message import EmailMessage
from email.utils import formatdate, make_msgid
from pathlib import Path

from forward_message import fill_message
from imap_store import append_message
from inbox import InboxError, fetch_message
from signing import add_archive_bcc, resolve_signing, sign_email


def _close_smtp(smtp):
    try:
        smtp.close()
    except OSError:
        pass


def _smtp_connection(settings):
    context = ssl.create_default_context()
    timeout = settings.get("timeout", 10)
    mode = settings.get("tls_mode", "implicit")
    if mode == "implicit":
        return smtplib.SMTP_SSL(settings["host"], settings["port"], context=context, timeout=timeout)
    if mode != "starttls":
        raise ValueError("Invalid SMTP TLS mode")
    smtp = smtplib.SMTP(settings["host"], settings["port"], timeout=timeout)
    try:
        smtp.ehlo()
        if not smtp.has_extn("starttls"):
            raise ssl.SSLError("SMTP server does not offer STARTTLS")
        smtp.starttls(context=context)
        smtp.ehlo()
        return smtp
    except Exception:
        _close_smtp(smtp)
        raise


def check_smtp(config):
    """Establish TLS and authenticate; never submits a message."""
    settings = config["smtp"]
    password = Path(settings["password_file"]).read_text(encoding="utf-8").rstrip("\r\n")
    smtp = None
    try:
        smtp = _smtp_connection(settings)
        smtp.login(settings["username"], password)
        return {"status": "ok", "tls_mode": settings.get("tls_mode", "implicit"), "authenticated": True}
    finally:
        if smtp is not None:
            _close_smtp(smtp)


def send_message(config, to, subject, body, cc=None, bcc=None, identity=None, body_format="plain", sign=None, forward=None):
    cc, bcc = list(cc or []), list(bcc or [])
    identity = identity or config["default_identity"]
    if identity not in config["identities"]:
        raise ValueError("Unknown sender identity")
    if body_format not in ("plain", "html"):
        raise ValueError("Invalid body format")
    if not to:
        raise ValueError("At least one recipient required")
    sender = config["identities"][identity]
    signed = resolve_signing(sender, sign)
    recipients = list(dict.fromkeys([*to, *cc, *bcc]))
    for recipient in recipients:
        address = Address(addr_spec=recipient)
        if not address.username or not address.domain:
            raise ValueError("Invalid recipient address")
    msg = EmailMessage(policy=policy.SMTP)
    msg["From"] = Address(display_name=sender["name"], addr_spec=sender["email"])
    msg["To"] = ", ".join(to)
    if cc:
        msg["Cc"] = ", ".join(cc)
    msg["Subject"] = subject
    msg["Date"] = formatdate(localtime=True)
    msg["Message-ID"] = make_msgid(domain=sender["email"].rsplit("@", 1)[-1])
    cte = "base64" if signed else "quoted-printable"
    if forward is None:
        msg.set_content(body, subtype=body_format, cte=cte)
    result = {
        "message_id": msg["Message-ID"],
        "from": sender["email"],
        "to": to,
        "cc": cc,
        "bcc": bcc,
        "subject": subject,
        "signed": False,
        "saved_to_sent": False,
    }
    try:
        if forward is not None:
            source = fetch_message(config, forward["message_ref"], check_age=False)
            if hashlib.sha256(source).hexdigest() != forward["sha256"]:
                return {**result, "status": "not_sent", "error": "source_changed"}
            fill_message(msg, source, body, cte=cte)
        wire = sign_email(msg, sender["email"], sender["signing"]) if signed else msg.as_bytes()
    except InboxError as exc:
        return {**result, "status": "not_sent", "error": str(exc)}
    except Exception as exc:
        return {**result, "status": "not_sent", "error": type(exc).__name__}
    result["signed"] = signed
    archived_wire = (
        add_archive_bcc(wire, bcc)
        if config["smtp"].get("archive_bcc_header", True)
        else wire
    )
    smtp = None
    submitting = False
    try:
        smtp_settings = config["smtp"]
        password = Path(smtp_settings["password_file"]).read_text(encoding="utf-8").rstrip("\r\n")
        smtp = _smtp_connection(smtp_settings)
        smtp.login(smtp_settings["username"], password)
        submitting = True
        refused = smtp.sendmail(sender["email"], recipients, wire)
        result["status"] = "partially_accepted" if refused else "accepted"
        result["accepted_recipients"] = [recipient for recipient in recipients if recipient not in refused]
        result["refused_recipients"] = list(refused)
    except (smtplib.SMTPRecipientsRefused, smtplib.SMTPDataError, smtplib.SMTPSenderRefused) as exc:
        result["status"] = "rejected"
        result["error"] = type(exc).__name__
    except Exception as exc:
        result["status"] = "delivery_unknown" if submitting else "not_sent"
        result["error"] = type(exc).__name__
    finally:
        if smtp is not None:
            _close_smtp(smtp)
    if result.get("status") in ("accepted", "partially_accepted"):
        try:
            storage = append_message("sent", archived_wire, config=config["imap"])
            result["sent_storage"] = storage
            result["saved_to_sent"] = storage["status"] == "saved"
        except Exception as exc:
            result["sent_storage"] = {"status": "not_saved", "error": type(exc).__name__}
        if not result["saved_to_sent"]:
            result["warning"] = "Email accepted by SMTP, but sent-folder storage was unsuccessful or uncertain. Do not resend the email."
    return result
