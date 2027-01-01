"""Web console for settings and approvals. Separate port, own password, no access for MCP clients."""

import json
import logging
import re
import secrets
import sqlite3
import threading
from contextlib import closing
from datetime import datetime, timezone
from email.errors import HeaderParseError
from pathlib import Path
from urllib.parse import urlsplit

import uvicorn
from cryptography import x509
from jinja2 import Environment, FileSystemLoader
from pydantic import ValidationError
from starlette.applications import Starlette
from starlette.concurrency import run_in_threadpool
from starlette.datastructures import Headers, MutableHeaders, UploadFile
from starlette.exceptions import HTTPException
from starlette.responses import HTMLResponse, JSONResponse, PlainTextResponse, RedirectResponse, Response
from starlette.routing import Route

import gate
from audit import connect
from audit_report import audited, init_events
from certificate_tools import certificate_status
from console_auth import MIN_PASSWORD, AuthError, ConsoleAuth, ensure_certificate
from container_config import ConfigurationError, ContainerSettings, load_settings
from container_server import send_config
from imap_store import check_imap
from mailer import check_smtp
from status_report import StatusAccess, report

logger = logging.getLogger("uvicorn.error")

PORT = 8443
_COOKIE = "__Host-mail-sender-console"
_MAX_BODY = 2 * 1024 * 1024
_HERE = Path(__file__).parent
_IDENTITY_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{0,39}")
_SECURITY_HEADERS = {
    "Content-Security-Policy": (
        "default-src 'none'; style-src 'self'; form-action 'self'; base-uri 'none'; frame-ancestors 'none'"
    ),
    "X-Content-Type-Options": "nosniff",
    "X-Frame-Options": "DENY",
    # no-referrer would turn the Origin header of our own forms into "null".
    "Referrer-Policy": "same-origin",
    "Cache-Control": "no-store",
}
_STATES = {
    "awaiting_approval": "Wartet auf Freigabe", "ready": "Freigegeben", "accepted": "Gesendet",
    "partially_accepted": "Teilweise gesendet", "rejected": "Abgelehnt", "not_sent": "Nicht gesendet",
    "processing": "In Arbeit oder unklar", "processing_or_unknown": "Unklar", "delivery_unknown": "Zustellung unklar",
}
_REASONS = {
    "approval_required_by_policy": "Freigabe für alle Mails eingestellt",
    "untrusted_recipient": "Empfänger nicht auf der Vertrauensliste",
    "bcc_present": "Blindkopie (BCC)",
    "multiple_recipients": "Mehrere Empfänger",
    "recipient_limit_exceeded": "Zu viele Empfänger",
}
_CERT_STAGES = {
    "pkcs12": "Die Zertifikatsdatei lässt sich mit diesem Passwort nicht öffnen.",
    "signer_validation": "Das Zertifikat ist abgelaufen, gehört zu einer anderen Adresse oder darf nicht signieren.",
    "signature_creation": "Mit diesem Schlüssel lässt sich keine Signatur erstellen.",
    "trust_verification": "Die Signatur lässt sich nicht prüfen.",
}
_LABELS = {
    "host": "Server", "port": "Port", "username": "Benutzername", "timeout": "Zeitlimit", "email": "E-Mail-Adresse",
    "drafts": "Ordner für Entwürfe", "sent": "Ordner für Gesendetes", "tls_mode": "Verschlüsselung",
    "hourly_limit": "Mails pro Stunde", "daily_limit": "Mails pro Tag", "max_recipients": "Empfänger pro Mail",
    "approval_above": "Freigabe ab Empfängerzahl", "expiry_minutes": "Gültigkeit", "folder": "Ordner",
    "trusted_recipients": "Vertrauensliste", "max_age_hours": "Zeitraum",
}


def _size(count):
    for unit, step in (("MB", 1_000_000), ("KB", 1_000)):
        if count >= step:
            return f"{count / step:.1f} {unit}".replace(".", ",")
    return f"{count} Bytes"


class ConsoleError(ValueError):
    """Shown to the operator. Must not contain secrets."""


class Call:
    """One request with its session and submitted form."""

    def __init__(self, request, form, token, session):
        self.request = request
        self.form = form
        self.token = token
        self.session = session

    def text(self, key):
        value = self.form.get(key, "")
        return value.strip() if isinstance(value, str) else ""

    def secret(self, key):
        """Secrets keep inner and outer spaces, only pasted line breaks are removed."""
        value = self.form.get(key, "")
        return value.strip("\r\n") if isinstance(value, str) else ""

    def file(self, key):
        value = self.form.get(key)
        return value if isinstance(value, bytes) and value else None

    def on(self, key):
        return key in self.form

    def number(self, key):
        try:
            return int(self.text(key))
        except ValueError:
            raise ConsoleError(f"Bitte eine ganze Zahl eingeben: {_LABELS[key]}.") from None

    def say(self, text, kind="ok"):
        self.session.messages.append((kind, text))


def _line(value, label):
    if any(ord(char) < 32 or ord(char) == 127 for char in value):
        raise ConsoleError(f"Unzulässige Steuerzeichen: {label}.")
    return value


def _validated(raw):
    try:
        return ContainerSettings.model_validate(raw)
    except ValidationError as exc:
        problems = []
        for error in exc.errors(include_input=False, include_url=False):
            names = [_LABELS[part] for part in error["loc"] if part in _LABELS]
            if names:
                problems.append(f"Ungültiger Wert: {names[-1]}")
            elif "Forwarding requires" in error["msg"]:
                problems.append("Weiterleiten braucht den Versandmodus und die Freigabe für unbekannte Empfänger")
            elif "Send mode requires" in error["msg"]:
                problems.append("Der Versandmodus braucht einen SMTP-Server und einen Ordner für Gesendetes")
            else:
                problems.append("Die Einstellungen passen nicht zusammen")
        raise ConsoleError(". ".join(dict.fromkeys(problems)) + ".") from None


class Limits:
    """Reject oversized bodies and cross-origin writes, add security headers to every response."""

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            return await self.app(scope, receive, send)

        async def secured(message):
            if message["type"] == "http.response.start":
                headers = MutableHeaders(scope=message)
                for name, value in _SECURITY_HEADERS.items():
                    headers[name] = value
            await send(message)

        headers = Headers(scope=scope)
        refusal = None
        if scope["method"] not in ("GET", "HEAD", "POST"):
            refusal = PlainTextResponse("Methode nicht erlaubt", 405)
        elif scope["method"] == "POST":
            length = headers.get("content-length", "")
            origin = urlsplit(headers.get("origin", ""))
            if not length.isdigit():
                refusal = PlainTextResponse("Längenangabe fehlt", 411)
            elif int(length) > _MAX_BODY:
                refusal = PlainTextResponse("Die Eingabe ist zu groß", 413)
            elif origin.scheme != "https" or not origin.netloc or origin.netloc != headers.get("host"):
                refusal = PlainTextResponse("Anfrage von fremder Seite abgelehnt", 403)
        received = 0

        async def limited():
            # A chunked body can be longer than the declared length.
            nonlocal received
            message = await receive()
            received += len(message.get("body", b""))
            if received > _MAX_BODY:
                raise HTTPException(413, "Die Eingabe ist zu groß")
            return message

        await (refusal or self.app)(scope, limited, secured)


class Console:
    def __init__(self, runtime, auth, status=None):
        self.runtime = runtime
        self.store = runtime.store
        self.auth = auth
        self.status = status
        self._changes = threading.Lock()
        runtime.on_drained = self._drained
        self._pages = Environment(
            loader=FileSystemLoader(_HERE / "console_templates"), autoescape=True,
            trim_blocks=True, lstrip_blocks=True)
        self._pages.filters["zeit"] = self._time
        self._pages.filters["groesse"] = _size
        self._pages.filters["status"] = lambda value: _STATES.get(value, value)
        self._pages.filters["grund"] = lambda value: _REASONS.get(value, value)

    @staticmethod
    def _time(value):
        if value is None:
            return ""
        if isinstance(value, str):
            value = datetime.fromisoformat(value)
        else:
            value = datetime.fromtimestamp(value, timezone.utc)
        return value.astimezone().strftime("%d.%m.%Y %H:%M %Z")  # Follows the TZ variable of the container.

    # Requests

    def app(self):
        get, post = ("GET",), ("POST",)
        routes = [
            ("/", self.overview, get), ("/queue", self.queue, get),
            ("/queue/{request_id:uuid}", self.message, get),
            ("/queue/{request_id:uuid}/{decision}", self.decide, post),
            ("/history", self.history, get),
            ("/servers", self.servers, get), ("/servers", self.save_servers, post),
            ("/servers/check", self.check_servers, post),
            ("/identities", self.identities, get), ("/identities", self.add_identity, post),
            ("/identities/{identity}", self.identity, get), ("/identities/{identity}", self.save_identity, post),
            ("/identities/{identity}/certificate", self.save_certificate, post),
            ("/identities/{identity}/certificate/remove", self.remove_certificate, post),
            ("/identities/{identity}/remove", self.remove_identity, post),
            ("/rules", self.rules, get), ("/rules", self.save_rules, post),
            ("/access", self.access, get), ("/access/token", self.new_token, post),
            ("/access/status-token", self.new_status_token, post),
            ("/access/status-token/remove", self.remove_status_token, post),
            ("/access/password", self.change_password, post), ("/access/reset", self.reset, post),
            ("/logout", self.log_out, post),
        ]
        table = [Route(path, self._protected(handler), methods=list(methods)) for path, handler, methods in routes]
        table += [
            Route("/login", self._public(self.login), methods=["GET", "POST"]),
            Route("/setup", self._public(self.setup), methods=["GET", "POST"]),
            Route("/console.css", self._stylesheet),
            Route("/status/v1", self._status, methods=["GET"]),
        ]
        app = Starlette(routes=table)
        app.add_middleware(Limits)
        return app

    async def _stylesheet(self, _request):
        return Response((_HERE / "console_templates" / "console.css").read_bytes(), media_type="text/css")

    async def _status(self, request):
        """For a dashboard. Neither a session nor the MCP token opens it, and it opens nothing else."""
        if self.status is None or not self.status.enabled:
            return PlainTextResponse("Nicht gefunden", 404)
        if not self.status.allows(request.headers.getlist("authorization")):
            return JSONResponse({"error": "Authentication required"}, 401, {"WWW-Authenticate": "Bearer"})
        try:
            return JSONResponse(await run_in_threadpool(self._report))
        except Exception as exc:
            logger.error("Status report failed: %s", type(exc).__name__)
            return JSONResponse({"error": "Status unavailable"}, 503)

    def _report(self):
        try:
            settings = self.store.load()
        except ConfigurationError:
            settings = None
        return report(settings, failed=self.runtime.error is not None)

    @staticmethod
    async def _form(request):
        if request.method != "POST":
            return {}
        result = {}
        async with request.form(max_files=8, max_fields=100, max_part_size=512 * 1024) as form:
            for key, value in form.items():
                result[key] = await value.read() if isinstance(value, UploadFile) else value
        return result

    def _protected(self, handler):
        async def endpoint(request):
            token = request.cookies.get(_COOKIE)
            # The queue refreshes itself. That must not keep an abandoned session alive.
            extend = request.query_params.get("auto") != "1"
            session = await run_in_threadpool(self.auth.session, token, extend=extend)
            if session is None:
                return RedirectResponse("/login" if self.auth.configured else "/setup", 303)
            form = await self._form(request)
            if request.method == "POST" and not secrets.compare_digest(
                str(form.get("csrf", "")).encode(), session.csrf.encode()
            ):
                return PlainTextResponse("Das Formular ist abgelaufen. Bitte die Seite neu laden.", 403)
            return await run_in_threadpool(self._run, handler, Call(request, form, token, session))

        return endpoint

    def _run(self, handler, call):
        try:
            return handler(call, **call.request.path_params)
        except (ConsoleError, AuthError, ConfigurationError) as exc:
            call.say(str(exc), "error")
        except Exception as exc:
            # The message could contain a value from the form, so only the type is logged.
            logger.error("Console request failed: %s", type(exc).__name__)
            call.say(f"Unerwarteter Fehler ({type(exc).__name__}). Es wurde nichts übernommen.", "error")
        if call.request.method == "GET":
            return self._page(call, "error.html", 500)
        back = call.request.url.path
        for suffix in ("/status-token/remove", "/status-token", "/check", "/token", "/password", "/reset",
                       "/certificate/remove", "/certificate", "/remove", "/approve", "/reject"):
            back = back.removesuffix(suffix)
        return RedirectResponse(back, 303)

    def _public(self, handler):
        async def endpoint(request):
            form = await self._form(request)
            return await run_in_threadpool(handler, request, form)

        return endpoint

    def _page(self, call, name, code=200, **values):
        messages, call.session.messages = call.session.messages, []
        html = self._pages.get_template(name).render(
            messages=messages, csrf=call.session.csrf, path=call.request.url.path,
            broken=self.runtime.error, **values)
        return HTMLResponse(html, code)

    def _signed_in(self, token, target="/"):
        response = RedirectResponse(target, 303)
        response.set_cookie(_COOKIE, token, path="/", secure=True, httponly=True, samesite="strict")
        return response

    # Login

    def _entry(self, name, error=None):
        html = self._pages.get_template(name).render(error=error, minimum=MIN_PASSWORD)
        return HTMLResponse(html, 403 if error else 200)

    def login(self, request, form):
        if not self.auth.configured:
            return RedirectResponse("/setup", 303)
        if request.method == "GET":
            return self._entry("login.html")
        try:
            token, _ = self.auth.log_in(str(form.get("password", "")))
        except AuthError as exc:
            logger.warning("Console login failed.")
            return self._entry("login.html", str(exc))
        return self._signed_in(token)

    def setup(self, request, form):
        if self.auth.configured:
            return RedirectResponse("/login", 303)
        self.auth.ensure_setup_code()
        if request.method == "GET":
            return self._entry("setup.html")
        password = str(form.get("password", ""))
        try:
            if password != form.get("repeat"):
                raise AuthError("Die beiden Passwörter sind verschieden.")
            token, _ = self.auth.set_up(str(form.get("code", "")), password)
        except AuthError as exc:
            return self._entry("setup.html", str(exc))
        return self._signed_in(token)

    def log_out(self, call):
        self.auth.log_out(call.token)
        response = RedirectResponse("/login", 303)
        response.delete_cookie(_COOKIE, path="/", secure=True, httponly=True, samesite="strict")
        return response

    def change_password(self, call):
        new = call.form.get("password", "")
        if new != call.form.get("repeat"):
            raise ConsoleError("Die beiden neuen Passwörter sind verschieden.")
        token, session = self.auth.change_password(str(call.form.get("current", "")), str(new))
        session.messages.append(("ok", "Passwort geändert. Alle anderen Sitzungen sind beendet."))
        return self._signed_in(token, "/access")

    # Settings

    def _change(self, call, change):
        """Apply a change to a copy of the settings, then test, save and activate it."""
        with self._changes:
            if call.text("revision") != self.store.revision():
                raise ConsoleError("Die Einstellungen wurden inzwischen geändert. Bitte noch einmal eingeben.")
            raw = self.store.load().model_dump()
            try:
                change(raw)
                settings = _validated(raw)
                self.runtime.apply(settings, lambda: self.store.save(settings))
            finally:
                self._remove_unused_files()
        self._record("console_settings", call.request.url.path)

    def _remove_unused_files(self):
        """Running requests may still read a replaced password. Call while holding the lock."""
        self.store.remove_unused_files(self.runtime.settings_in_use())

    def _drained(self):
        with self._changes:
            self._remove_unused_files()

    def _record(self, phase, detail):
        logger.info("Console: %s %s", phase, detail)
        try:
            config = self._send_config()
            if config:
                audited(config, phase, None, lambda: {"status": "changed"})
        except (ConfigurationError, sqlite3.Error):
            logger.warning("Console change could not be added to the audit history.")

    def _send_config(self):
        settings = self.store.load()
        return send_config(settings) if settings.mode == "send" else None

    def _require_send_config(self):
        config = self._send_config()
        if config is None:
            raise ConsoleError("Der Versand ist ausgeschaltet. Es gibt keine Warteliste.")
        return config

    # Queue

    def overview(self, call):
        settings = self.store.load()
        pending, usage, certificates = [], None, []
        if settings.mode == "send":
            config = send_config(settings)
            pending = gate.list_pending(config)
            with gate.transaction(config) as (db, now):
                usage = [db.execute("SELECT COUNT(*) FROM prepared_requests WHERE claimed_at>?", (now - span,))
                         .fetchone()[0] for span in (3600, 86400)]
            certificates = [certificate_status(name, sender) for name, sender in config["identities"].items()
                            if sender.get("signing")]
        return self._page(call, "overview.html", settings=settings, usage=usage, certificates=certificates,
                          waiting=sum(item["status"] == "awaiting_approval" for item in pending),
                          managed=self.store.active == self.store.managed)

    def queue(self, call):
        return self._page(call, "queue.html", entries=gate.list_pending(self._require_send_config()))

    def message(self, call, request_id):
        config = self._require_send_config()
        entry = next((item for item in gate.list_pending(config) if item["request_id"] == str(request_id)), None)
        if entry is None:
            call.say("Diese Mail wartet nicht mehr. Sie wurde gesendet, abgelehnt oder ist abgelaufen.", "error")
            return RedirectResponse("/queue", 303)
        return self._page(call, "message.html", entry=entry, message=entry["payload"]["message"],
                          sender=entry["payload"]["sender"], excerpt=entry["payload"].get("excerpt"),
                          sending=config["security"]["send_enabled"])

    def decide(self, call, request_id, decision):
        actions = {"approve": gate.approve, "reject": gate.reject}
        if decision not in actions:
            return PlainTextResponse("Nicht gefunden", 404)
        config = self._require_send_config()
        try:
            audited(config, f"console_{decision}", str(request_id),
                    lambda: actions[decision](config, str(request_id), call.text("sha256")))
        except ValueError:
            raise ConsoleError("Die Mail wartet nicht mehr oder wurde geändert. Es wurde nichts entschieden.") from None
        call.say("Freigegeben. Der Agent kann die Mail jetzt senden." if decision == "approve"
                 else "Abgelehnt. Die Mail wird nicht gesendet.")
        return RedirectResponse("/queue", 303)

    def history(self, call):
        config = self._require_send_config()
        init_events(config)
        with closing(connect(config)) as db:
            sent = [dict(row) for row in db.execute(
                "SELECT request_id, created_at, state, metadata_json, result_json FROM send_requests"
                " ORDER BY created_at DESC LIMIT 100")]
            events = [dict(row) for row in db.execute(
                "SELECT started_at, phase, status, request_id FROM audit_events"
                " WHERE phase LIKE 'console_%' ORDER BY id DESC LIMIT 50")]
        for row in sent:
            row["message"] = json.loads(row.pop("metadata_json"))
            row["result"] = json.loads(row.pop("result_json") or "{}")
        return self._page(call, "history.html", sent=sent, events=events)

    # Servers

    def servers(self, call):
        settings = self.store.load()
        return self._page(call, "servers.html", settings=settings, revision=self.store.revision())

    def save_servers(self, call):
        def change(raw):
            raw["mode"] = "send" if call.on("send_mode") else "drafts"
            old_imap = raw["imap"]
            imap = {
                "host": _line(call.text("imap_host"), "IMAP-Server"), "port": self._port(call, "imap_port"),
                "username": _line(call.text("imap_username"), "IMAP-Benutzername"),
                "timeout": old_imap["timeout"],
                "folders": {"drafts": _line(call.text("drafts"), "Ordner für Entwürfe"),
                            "sent": _line(call.text("sent"), "Ordner für Gesendetes") or None},
            }
            imap["password_file"] = self._password(call, "imap", imap, old_imap)
            raw["imap"] = imap
            old_smtp = raw["smtp"]
            if call.text("smtp_host"):
                smtp = {
                    "host": _line(call.text("smtp_host"), "SMTP-Server"), "port": self._port(call, "smtp_port"),
                    "username": _line(call.text("smtp_username"), "SMTP-Benutzername"),
                    "tls_mode": call.text("tls_mode"), "archive_bcc_header": call.on("archive_bcc_header"),
                    "timeout": old_smtp["timeout"] if old_smtp else 10,
                }
                smtp["password_file"] = self._password(call, "smtp", smtp, old_smtp)
                raw["smtp"] = smtp
            else:
                raw["smtp"] = None

        self._change(call, change)
        call.say("Gespeichert und aktiv.")
        return self.check_servers(call)

    @staticmethod
    def _port(call, key):
        try:
            return int(call.text(key))
        except ValueError:
            raise ConsoleError("Bitte den Port als Zahl eingeben.") from None

    def _password(self, call, kind, new, old):
        password = call.secret(f"{kind}_password")
        if password:
            if "\n" in password or "\r" in password:
                raise ConsoleError(f"Das {kind.upper()}-Passwort darf keinen Zeilenumbruch enthalten.")
            return self.store.add_file(f"{kind}-password", password.encode("utf-8"))
        # Otherwise a stored password could be sent to a server of someone else's choice.
        if old is None or any(new[key] != old[key] for key in ("host", "port", "username")):
            raise ConsoleError(f"Server oder Benutzer geändert: Bitte auch das {kind.upper()}-Passwort eingeben.")
        return old["password_file"]

    def check_servers(self, call):
        settings = self.store.load().model_dump()
        folders = [name for name in settings["imap"]["folders"].values() if name]
        if settings["forwarding"]:
            folders.append(settings["forwarding"]["folder"])
        imap = check_imap(settings["imap"], folders)
        if imap["status"] == "ok":
            call.say("IMAP: Anmeldung und Ordner in Ordnung.")
        elif imap["status"] == "folder_missing":
            call.say("IMAP: Anmeldung in Ordnung, Ordner nicht gefunden: " + ", ".join(imap["missing"]), "error")
        else:
            call.say(f"IMAP: Verbindung oder Anmeldung fehlgeschlagen ({imap['error']}).", "error")
        if settings["smtp"]:
            try:
                check_smtp(settings)
                call.say("SMTP: Anmeldung in Ordnung.")
            except Exception as exc:
                call.say(f"SMTP: Verbindung oder Anmeldung fehlgeschlagen ({type(exc).__name__}).", "error")
        return RedirectResponse("/servers", 303)

    # Identities and certificates

    def identities(self, call):
        return self._page(call, "identities.html", settings=self.store.load(), revision=self.store.revision())

    @staticmethod
    def _identity(raw, name):
        if name not in raw["identities"]:
            raise ConsoleError("Diese Identität gibt es nicht mehr.")
        return raw["identities"][name]

    def add_identity(self, call):
        name = call.text("id")
        if not _IDENTITY_ID.fullmatch(name):
            raise ConsoleError("Das Kürzel darf nur Buchstaben, Ziffern, Binde- und Unterstriche enthalten.")

        def change(raw):
            if name in raw["identities"]:
                raise ConsoleError("Dieses Kürzel gibt es schon.")
            raw["identities"][name] = {"name": _line(call.text("name"), "Name"), "email": call.text("email")}

        self._change(call, change)
        call.say("Identität angelegt.")
        return RedirectResponse(f"/identities/{name}", 303)

    def identity(self, call, identity):
        settings = self.store.load()
        if identity not in settings.identities:
            return RedirectResponse("/identities", 303)
        sender = settings.identities[identity].model_dump(exclude_none=True)
        return self._page(call, "identity.html", id=identity, sender=sender, revision=self.store.revision(),
                          default=settings.default_identity == identity, only=len(settings.identities) == 1,
                          certificate=certificate_status(identity, sender) if "signing" in sender else None)

    def _check_certificate(self, identity, sender):
        result = certificate_status(identity, sender)
        if not result["signing_ready"]:
            if result["status"] == "trust_error":
                raise ConsoleError("Der Aussteller des Zertifikats ist nicht vertrauenswürdig. "
                                   "Es fehlt vermutlich das Zwischen- oder CA-Zertifikat.")
            raise ConsoleError(_CERT_STAGES.get(result.get("error_stage"), "Das Zertifikat ist nicht verwendbar."))

    def save_identity(self, call, identity):
        def change(raw):
            sender = self._identity(raw, identity)
            sender["name"] = _line(call.text("name"), "Name")
            sender["email"] = call.text("email")
            sender["signature"] = call.text("signature").replace("\r\n", "\n") or None
            if call.on("default"):
                raw["default_identity"] = identity
            if sender["signing"]:
                self._check_certificate(identity, sender)

        self._change(call, change)
        call.say("Gespeichert und aktiv.")
        return RedirectResponse(f"/identities/{identity}", 303)

    def save_certificate(self, call, identity):
        archive, password = call.file("certificate"), call.secret("certificate_password")
        if not archive or not password:
            raise ConsoleError("Bitte Zertifikatsdatei (.p12 oder .pfx) und Passwort angeben.")

        def change(raw):
            sender = self._identity(raw, identity)
            signing = {
                "certificate_file": self.store.add_file("certificate", archive),
                "password_file": self.store.add_file("certificate-password", password.encode("utf-8")),
            }
            old = sender["signing"] or {}
            for key, label in (("intermediate_file", "Zwischenzertifikat"), ("trust_bundle_file", "CA-Zertifikate")):
                if data := call.file(key):
                    try:
                        x509.load_pem_x509_certificates(data)
                    except ValueError:
                        raise ConsoleError(f"{label}: Bitte eine PEM-Datei hochladen.") from None
                    signing[key] = self.store.add_file(key.removesuffix("_file"), data)
                elif old.get(key) and not call.on(f"drop_{key}"):
                    signing[key] = old[key]
            sender["signing"] = signing
            self._check_certificate(identity, sender)

        self._change(call, change)
        call.say("Zertifikat geprüft und aktiv.")
        return RedirectResponse(f"/identities/{identity}", 303)

    def remove_certificate(self, call, identity):
        def change(raw):
            self._identity(raw, identity)["signing"] = None

        self._change(call, change)
        call.say("Zertifikat entfernt. Mails dieser Identität werden nicht mehr signiert.")
        return RedirectResponse(f"/identities/{identity}", 303)

    def remove_identity(self, call, identity):
        def change(raw):
            self._identity(raw, identity)
            if raw["default_identity"] == identity:
                raise ConsoleError("Die Standardidentität lässt sich nicht entfernen.")
            del raw["identities"][identity]

        self._change(call, change)
        call.say("Identität entfernt.")
        return RedirectResponse("/identities", 303)

    # Rules

    def rules(self, call):
        return self._page(call, "rules.html", settings=self.store.load(), revision=self.store.revision())

    def save_rules(self, call):
        recipients = {}
        for value in re.split(r"[\s,;]+", call.text("trusted_recipients")):
            if value:
                try:
                    recipients.setdefault(value.lower(), gate.address(value))
                except (ValueError, IndexError, HeaderParseError):
                    raise ConsoleError(f"Ungültige Adresse in der Vertrauensliste: {value[:100]}") from None

        def change(raw):
            policy = raw["security"]
            for key in ("send_enabled", "operator_approval", "approval_for_all", "approval_for_untrusted",
                        "approval_for_bcc"):
                policy[key] = call.on(key)
            for key in ("hourly_limit", "daily_limit", "max_recipients", "approval_above", "expiry_minutes"):
                policy[key] = call.number(key)
            policy["trusted_recipients"] = sorted(recipients.values(), key=str.lower)
            raw["forwarding"] = {
                "folder": _line(call.text("folder"), "Ordner"), "max_age_hours": call.number("max_age_hours"),
            } if call.on("forwarding") else None

        self._change(call, change)
        call.say("Regeln gespeichert und aktiv. Bereits erteilte Freigaben musst du nach einer Regeländerung erneuern.")
        return RedirectResponse("/rules", 303)

    # Access

    def access(self, call):
        try:
            settings = self.store.load()
        except ConfigurationError:
            settings = None
        return self._access_page(call, settings)

    def _access_page(self, call, settings, **shown):
        return self._page(call, "access.html", settings=settings, revision=self.store.revision(),
                          minimum=MIN_PASSWORD, managed=self.store.active == self.store.managed,
                          status_enabled=self.status is not None and self.status.enabled, **shown)

    def new_token(self, call):
        token = secrets.token_urlsafe(32)

        def change(raw):
            raw["access"]["direct_token_file"] = self.store.add_file("direct-token", token.encode("ascii"))

        self._change(call, change)
        return self._access_page(call, self.store.load(), token=token)

    def new_status_token(self, call):
        token = self.status.create()
        self._record("console_status_token", "created")
        try:
            settings = self.store.load()
        except ConfigurationError:
            settings = None
        return self._access_page(call, settings, status_token=token)

    def remove_status_token(self, call):
        self.status.revoke()
        self._record("console_status_token", "removed")
        call.say("Die Statusabfrage ist ausgeschaltet. Das bisherige Token gilt nicht mehr.")
        return RedirectResponse("/access", 303)

    def reset(self, call):
        with self._changes:
            if self.store.active != self.store.managed:
                raise ConsoleError("Es gilt bereits die eingebundene Datei.")
            self.runtime.apply(load_settings(self.store.mounted), self.store.reset)
            self._remove_unused_files()
        self._record("console_reset", "")
        call.say("Zurückgesetzt. Es gilt wieder die eingebundene Einstellungsdatei.")
        return RedirectResponse("/access", 303)


def start_console(runtime):
    """Serve the console in its own thread: mail tools block the event loop of the MCP server."""
    root = runtime.store.root
    cert, key, fingerprint = ensure_certificate(root)
    auth = ConsoleAuth(root)
    auth.ensure_setup_code()
    print(f"Mail Sender console: https://<docker-host>:{PORT} SHA-256 fingerprint {fingerprint}", flush=True)
    server = uvicorn.Server(uvicorn.Config(
        Console(runtime, auth, StatusAccess(root)).app(), host="0.0.0.0", port=PORT, access_log=False, lifespan="off",
        ssl_certfile=str(cert), ssl_keyfile=str(key), server_header=False))
    thread = threading.Thread(target=server.run, name="console", daemon=True)
    thread.start()

    def stop():
        server.should_exit = True
        thread.join(5)

    return stop
