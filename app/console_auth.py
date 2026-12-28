"""Password, sessions and TLS certificate of the web console."""

import hashlib
import ipaddress
import json
import secrets
import threading
import time
from datetime import datetime, timedelta, timezone
from hmac import compare_digest

from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import NameOID

from config_store import write_private

MIN_PASSWORD = 12
_MAX_PASSWORD = 1024
_IDLE_SECONDS = 30 * 60
_SESSION_SECONDS = 12 * 3600
_FREE_ATTEMPTS = 5
_MAX_WAIT = 15 * 60
_CODE_ALPHABET = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"


class AuthError(ValueError):
    """The console login or setup was refused."""


class Session:
    def __init__(self, account):
        self.account = account
        self.csrf = secrets.token_urlsafe(32)
        self.created = self.seen = time.monotonic()
        self.messages = []


class ConsoleAuth:
    def __init__(self, root, announce=lambda text: print(text, flush=True)):
        self.path = root / "password.json"
        self._announce = announce
        self._lock = threading.RLock()
        self._sessions = {}
        self._setup_code = None
        self._failures = 0
        self._blocked_until = 0.0

    def _stored(self):
        try:
            return json.loads(self.path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return None

    @property
    def configured(self):
        return self.path.exists()

    def forget_password(self):
        self.path.unlink(missing_ok=True)

    def ensure_setup_code(self):
        """Create the one-time code and print it to the container log."""
        with self._lock:
            if self.configured or self._setup_code:
                return
            code = "".join(secrets.choice(_CODE_ALPHABET) for _ in range(16))
            self._setup_code = code
            self._announce("Mail Sender console setup code: " + "-".join(code[i:i + 4] for i in range(0, 16, 4)))

    @staticmethod
    def _hash(password, salt):
        return hashlib.scrypt(password.encode("utf-8"), salt=salt, n=2**15, r=8, p=1, maxmem=64 * 2**20)

    def _attempt(self, check):
        """Run one guess. After repeated failures every further guess has to wait."""
        with self._lock:
            wait = self._blocked_until - time.monotonic()
            if wait > 0:
                raise AuthError(f"Zu viele Fehlversuche. Bitte {int(wait) + 1} Sekunden warten.")
            if check():
                self._failures = 0
                return True
            self._failures += 1
            if self._failures >= _FREE_ATTEMPTS:
                self._blocked_until = time.monotonic() + min(
                    _MAX_WAIT, 10 * 2 ** min(self._failures - _FREE_ATTEMPTS, 10))
            return False

    def _write_password(self, password):
        if len(password) < MIN_PASSWORD:
            raise AuthError(f"Das Passwort braucht mindestens {MIN_PASSWORD} Zeichen.")
        if len(password) > _MAX_PASSWORD:
            raise AuthError("Das Passwort ist zu lang.")
        salt = secrets.token_bytes(16)
        record = {"scheme": "scrypt-32768-8-1", "salt": salt.hex(), "hash": self._hash(password, salt).hex()}
        write_private(self.path, json.dumps(record).encode("ascii"))

    def _matches(self, password):
        record = self._stored()
        if record is None or len(password) > _MAX_PASSWORD:
            return False
        return compare_digest(self._hash(password, bytes.fromhex(record["salt"])), bytes.fromhex(record["hash"]))

    def set_up(self, code, password):
        with self._lock:
            if self.configured:
                raise AuthError("Die Konsole ist bereits eingerichtet.")
            given = "".join(char for char in code.upper() if char.isalnum())
            expected = self._setup_code or ""
            if not self._attempt(lambda: bool(expected) and compare_digest(given.encode(), expected.encode())):
                raise AuthError("Der Einrichtungscode stimmt nicht.")
            self._write_password(password)
            self._setup_code = None
            return self._open_session()

    def log_in(self, password):
        with self._lock:
            if not self._attempt(lambda: self._matches(password)):
                raise AuthError("Das Passwort stimmt nicht.")
            return self._open_session()

    def change_password(self, current, new):
        """Replace the password. All existing sessions end."""
        with self._lock:
            if not self._attempt(lambda: self._matches(current)):
                raise AuthError("Das bisherige Passwort stimmt nicht.")
            self._write_password(new)
            return self._open_session()

    def _open_session(self):
        now = time.monotonic()
        self._sessions = {key: item for key, item in self._sessions.items() if self._alive(item, now)}
        token = secrets.token_urlsafe(32)
        session = Session(self._stored()["salt"])
        self._sessions[self._key(token)] = session
        return token, session

    @staticmethod
    def _key(token):
        return hashlib.sha256(token.encode("utf-8", "replace")).digest()

    @staticmethod
    def _alive(session, now):
        return now - session.seen < _IDLE_SECONDS and now - session.created < _SESSION_SECONDS

    def session(self, token, *, extend=True):
        if not token:
            return None
        with self._lock:
            session = self._sessions.get(self._key(token))
            record = self._stored()
            now = time.monotonic()
            # The salt changes with the password, which ends all older sessions.
            if session is None or record is None or session.account != record["salt"] or not self._alive(session, now):
                self._sessions.pop(self._key(token), None)
                return None
            if extend:
                session.seen = now
            return session

    def log_out(self, token):
        with self._lock:
            self._sessions.pop(self._key(token or ""), None)


def ensure_certificate(root):
    """Create or renew the self-signed certificate. Returns the paths and the fingerprint."""
    cert_path, key_path = root / "console-cert.pem", root / "console-key.pem"
    now = datetime.now(timezone.utc)
    try:
        cert = x509.load_pem_x509_certificate(cert_path.read_bytes())
        key = serialization.load_pem_private_key(key_path.read_bytes(), None)
        if cert.public_key() == key.public_key() and cert.not_valid_after_utc - now > timedelta(days=30):
            return cert_path, key_path, cert.fingerprint(hashes.SHA256()).hex(":").upper()
    except (OSError, ValueError):
        pass
    key = ec.generate_private_key(ec.SECP256R1())
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "Mail Sender Console")])
    cert = (
        x509.CertificateBuilder()
        .subject_name(name).issuer_name(name).public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - timedelta(days=1)).not_valid_after(now + timedelta(days=800))
        .add_extension(x509.SubjectAlternativeName([
            x509.DNSName("localhost"), x509.IPAddress(ipaddress.ip_address("127.0.0.1"))]), critical=False)
        .add_extension(x509.BasicConstraints(ca=False, path_length=None), critical=True)
        .sign(key, hashes.SHA256())
    )
    write_private(key_path, key.private_bytes(
        serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()))
    write_private(cert_path, cert.public_bytes(serialization.Encoding.PEM))
    return cert_path, key_path, cert.fingerprint(hashes.SHA256()).hex(":").upper()
