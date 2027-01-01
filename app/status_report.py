"""Read-only status for a dashboard: one state, one fixed sentence and counts. Never an address, a subject or a name."""

import hashlib
import secrets
import time
from contextlib import closing
from datetime import datetime, timezone
from hmac import compare_digest
from pathlib import Path

from cryptography.hazmat.primitives.serialization import pkcs12

import gate
from audit import connect
from certificate_tools import expiry_status
from config_store import write_private
from container_server import send_config

_DAY = 86400


class StatusAccess:
    """A token that opens the status report and nothing else. Only its hash is stored."""

    def __init__(self, root):
        self.path = root / "status-token.sha256"

    def _stored(self):
        try:
            return self.path.read_bytes()
        except FileNotFoundError:
            return None

    @property
    def enabled(self):
        return self.path.exists()

    def create(self):
        token = secrets.token_urlsafe(32)
        write_private(self.path, self._digest(token.encode("ascii")))
        return token

    def revoke(self):
        self.path.unlink(missing_ok=True)

    def allows(self, values):
        """Take all Authorization headers of a request. Exactly one may be there."""
        stored = self._stored()
        if stored is None or len(values) != 1 or not values[0].startswith("Bearer "):
            return False
        return compare_digest(self._digest(values[0][7:].encode("utf-8", "replace")), stored)

    @staticmethod
    def _digest(token):
        return hashlib.sha256(token).hexdigest().encode("ascii")


def _certificate_days(config):
    """Days until the first signing certificate expires, None without one. Raises if one cannot be read."""
    days = []
    for sender in config["identities"].values():
        if signing := sender.get("signing"):
            password = Path(signing["password_file"]).read_bytes().rstrip(b"\r\n")
            _, cert, _ = pkcs12.load_key_and_certificates(Path(signing["certificate_file"]).read_bytes(), password)
            if cert is None:
                raise ValueError("Certificate missing")
            days.append((cert.not_valid_after_utc - datetime.now(timezone.utc)).days)
    return min(days, default=None)


def _sent(config, since):
    """Mails that the server accepted, and those whose outcome is not known."""
    with closing(connect(config)) as db:
        states = dict(db.execute(
            "SELECT state, COUNT(*) FROM send_requests WHERE created_at>=? GROUP BY state",
            (datetime.fromtimestamp(since, timezone.utc).isoformat(),)).fetchall())
        # Claimed for sending, but the process ended before the send was recorded. gate.status calls this unclear, too.
        lost = db.execute("SELECT COUNT(*) FROM prepared_requests WHERE state='claimed' AND claimed_at>=? "
                          "AND request_id NOT IN (SELECT request_id FROM send_requests)", (since,)).fetchone()[0]
    return (states.get("accepted", 0) + states.get("partially_accepted", 0),
            sum(states.get(name, 0) for name in ("processing", "processing_or_unknown", "delivery_unknown")) + lost)


def report(settings, failed=False):
    """settings is None when the active settings cannot be used. failed: the mail service did not start with them."""
    values = {}
    if settings is None:
        state, text = "error", "Die Einstellungen sind ungültig"
    elif failed:
        state, text = "error", "Der Maildienst ist mit diesen Einstellungen nicht gestartet"
    elif settings.mode != "send":
        state, text = "ok", "Nur Entwürfe, kein Versand"
    else:
        config = send_config(settings)
        waiting = sum(item["status"] == "awaiting_approval" for item in gate.list_pending(config))
        sent, unclear = _sent(config, time.time() - _DAY)
        values = {"awaiting_approval": waiting, "sent_24h": sent, "unclear_24h": unclear}
        readable = True
        try:
            days = _certificate_days(config)
        except (OSError, ValueError):
            days, readable = None, False
        if days is not None:
            values["certificate_days"] = days
        state = "warning"
        if not readable:
            text = "Ein Signaturzertifikat ist nicht lesbar"
        elif days is not None and days < 0:
            text = "Ein Signaturzertifikat ist abgelaufen"
        elif waiting:
            text = "1 Mail wartet auf Freigabe" if waiting == 1 else f"{waiting} Mails warten auf Freigabe"
        elif unclear:
            text = "Bei einem Versand ist das Ergebnis unklar" if unclear == 1 else "Mehrere Sendungen sind unklar"
        elif days is not None and expiry_status(days) in ("critical", "urgent", "warning"):
            text = "Ein Signaturzertifikat läuft bald ab"
        elif not settings.security.send_enabled:
            text = "Der Versand ist angehalten"
        else:
            state, text = "ok", "Bereit"
    return {"schema": 1, "state": state, "text": text, "values": values,
            "updated": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")}
