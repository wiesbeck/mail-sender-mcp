import asyncio
import re
import socket
import threading
import time
from datetime import datetime, timedelta, timezone
from email.message import EmailMessage
from pathlib import Path
from uuid import uuid4

import pytest
import uvicorn
import yaml
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.hazmat.primitives.serialization import pkcs12
from cryptography.x509.oid import ExtendedKeyUsageOID, NameOID
from starlette.responses import PlainTextResponse
from starlette.testclient import TestClient

import console
import container_server
import gate
from config_store import ConfigStore
from console_auth import ConsoleAuth
from forward_message import inspect_source
from runtime import Runtime
from status_report import StatusAccess
from test_portable_send_api import _send_config
from test_runtime import Harness, _names

PASSWORD = "correct horse battery"
BASE = "https://nas.example.invalid:8443"


def _files(browser, expected):
    """Replaced secrets disappear once the previous settings are no longer in use."""
    deadline = time.monotonic() + 5
    while len(found := list(browser.store.files.iterdir())) != expected and time.monotonic() < deadline:
        time.sleep(0.01)
    return len(found) == expected


class Browser:
    def __init__(self, app, runtime, store, auth):
        self.http = TestClient(app, base_url=BASE, follow_redirects=False)
        self.runtime, self.store, self.auth = runtime, store, auth

    def page(self, path):
        response = self.http.get(path)
        assert response.status_code == 200, (path, response.status_code, response.text[:300])
        return response.text

    def fields(self, path):
        """Collect what a browser would submit for the first settings form of a page."""
        html = self.page(path)
        result = {name: re.search(rf'name="{name}" value="([^"]*)"', html)[1]
                  for name in ("csrf", "revision") if f'name="{name}"' in html}
        return result

    def post(self, path, data=None, *, form=None, origin=BASE, **kwargs):
        values = {**self.fields(form or path), **(data or {})}
        return self.http.post(path, data=values, headers={"Origin": origin} if origin else {}, **kwargs)

    def messages(self, path="/access"):
        return re.findall(r'<p class="note (\w+)" role="status">([^<]*)', self.page(path))

    @property
    def config(self):
        return container_server.send_config(self.store.load())


@pytest.fixture
def browser(tmp_path, monkeypatch):
    path, _ = _send_config(tmp_path)
    raw = yaml.safe_load(path.read_text())
    raw["identities"]["fixture"].pop("signing")
    path.write_text(yaml.safe_dump(raw))
    monkeypatch.setenv("MAIL_SENDER_SEND_DB", str(tmp_path / "db" / "audit.sqlite"))
    monkeypatch.setattr(console, "check_imap", lambda config, folders: {"status": "ok"})
    monkeypatch.setattr(console, "check_smtp", lambda config: {"status": "ok"})
    store = ConfigStore(path, tmp_path / "console")
    store.prepare()
    lines = []
    auth = ConsoleAuth(store.root, announce=lines.append)
    runtime = Runtime(store, container_server.build_app)
    with Harness(runtime) as harness:
        browser = Browser(console.Console(runtime, auth, StatusAccess(store.root)).app(), runtime, store, auth)
        browser.harness, browser.log = harness, lines
        browser.http.get("/setup")
        response = browser.http.post("/setup", headers={"Origin": BASE}, data={
            "code": lines[0].rsplit(" ", 1)[1], "password": PASSWORD, "repeat": PASSWORD})
        assert response.status_code == 303 and response.headers["location"] == "/"
        yield browser


SERVERS = {
    "imap_host": "imap.example.invalid", "imap_port": "993", "imap_username": "sender@example.invalid",
    "drafts": "Drafts", "sent": "Sent", "send_mode": "on", "smtp_host": "smtp.example.invalid", "smtp_port": "465",
    "smtp_username": "sender@example.invalid", "tls_mode": "implicit", "archive_bcc_header": "on",
}
RULES = {
    "send_enabled": "on", "operator_approval": "on", "approval_for_untrusted": "on", "approval_for_bcc": "on",
    "hourly_limit": "7", "daily_limit": "20", "max_recipients": "5", "approval_above": "3", "expiry_minutes": "60",
    "folder": "INBOX", "max_age_hours": "24", "trusted_recipients": "b@example.invalid\r\nA@example.invalid, b@example.invalid",
}


def _mail(browser, body="Hello", **kwargs):
    rid = str(uuid4())
    result = gate.prepare(browser.config, rid, ["you@example.invalid"], "Dinner", body, **kwargs)
    return rid, result["sha256"]


ROUTES = [route for route in console.Console(type("R", (), {"store": None, "error": None})(), None).app().routes
          if route.path not in ("/login", "/setup", "/console.css", "/status/v1")]


@pytest.mark.parametrize("route", ROUTES, ids=lambda route: f"{sorted(route.methods)[-1]} {route.path}")
def test_every_page_and_action_requires_a_login(browser, route):
    path = re.sub(r"\{request_id:uuid\}", str(uuid4()), route.path).replace("{decision}", "approve").replace(
        "{identity}", "fixture")
    stranger = TestClient(browser.http.app, base_url=BASE, follow_redirects=False)
    method = "POST" if "POST" in route.methods else "GET"
    response = stranger.request(method, path, headers={"Origin": BASE}, data={} if method == "POST" else None)
    assert response.status_code == 303 and response.headers["location"] == "/login"


@pytest.mark.parametrize("route", [route for route in ROUTES if "POST" in route.methods], ids=lambda route: route.path)
def test_every_action_requires_the_form_token_and_the_same_origin(browser, route):
    path = re.sub(r"\{request_id:uuid\}", str(uuid4()), route.path).replace("{decision}", "approve").replace(
        "{identity}", "fixture")
    csrf = browser.fields("/access")["csrf"]
    before = browser.store.revision()
    for origin, data in ((BASE, {}), (BASE, {"csrf": "wrong"}), ("https://nas.example.invalid:5001", {"csrf": csrf}),
                         ("http://nas.example.invalid:8443", {"csrf": csrf}), ("null", {"csrf": csrf}), (None, {"csrf": csrf})):
        response = browser.http.post(path, data=data, headers={"Origin": origin} if origin else {})
        assert response.status_code in (403, 411), (origin, data)
    assert browser.store.revision() == before and browser.page("/")


def test_responses_are_locked_down(browser):
    response = browser.http.get("/access")
    policy = response.headers["content-security-policy"]
    assert "default-src 'none'" in policy and "script-src" not in policy and "frame-ancestors 'none'" in policy
    assert response.headers["cache-control"] == "no-store" and "<script" not in response.text
    login = browser.http.post("/login", data={"password": PASSWORD}, headers={"Origin": BASE})
    cookie = login.headers["set-cookie"].lower()
    assert cookie.startswith("__host-") and all(part in cookie for part in ("secure", "httponly", "samesite=strict"))
    big = browser.http.post("/login", content=b"x" * (3 * 1024 * 1024), headers={"Origin": BASE})
    assert big.status_code == 413


def test_all_pages_render(browser):
    for path in ("/", "/queue", "/history", "/rules", "/identities", "/identities/fixture", "/servers", "/access"):
        assert "<h1>" in browser.page(path)


def test_approval_covers_exactly_the_displayed_mail(browser):
    rid, digest = _mail(browser, body="<b>Hi</b><script>alert(1)</script>", body_format="html")
    assert "Dinner" in browser.page("/queue")
    html = browser.page(f"/queue/{rid}")
    assert "you@example.invalid" in html and "<script" not in html and "&lt;script&gt;" in html and " sandbox " in html
    browser.post(f"/queue/{rid}/approve", {"sha256": "0" * 64}, form=f"/queue/{rid}")
    assert gate.get_status(browser.config, rid)["status"] == "awaiting_approval"
    browser.post(f"/queue/{rid}/approve", {"sha256": digest}, form=f"/queue/{rid}")
    assert gate.get_status(browser.config, rid)["status"] == "ready"
    sent = []
    gate.dispatch(browser.config, rid, lambda **mail: sent.append(mail) or {"status": "accepted"})
    assert sent[0]["body"].startswith("<b>Hi</b>")
    history = browser.page("/history")
    assert "Dinner" in history and "Gesendet" in history and "Freigabe" in history


def test_rejected_mail_is_not_sent(browser):
    rid, digest = _mail(browser)
    browser.post(f"/queue/{rid}/reject", {"sha256": digest}, form=f"/queue/{rid}")
    assert gate.dispatch(browser.config, rid, lambda **mail: pytest.fail("sent"))["status"] == "rejected"
    assert browser.http.get(f"/queue/{rid}").status_code == 303


def _forward(browser, raw):
    """A prepared forward as the tool prepare_forward stores it, and its page in the console."""
    details = inspect_source(raw)
    excerpt, rid = details.pop("excerpt"), str(uuid4())
    gate.prepare(browser.config, rid, ["you@example.invalid"], "Fwd", "Note", excerpt=excerpt,
                 forward={"message_ref": "1:2", "sha256": "0" * 64, **details})
    return browser.page(f"/queue/{rid}")


def _original(plain, html=None, files=()):
    message = EmailMessage()
    message["From"], message["Subject"], message["To"] = '"<i>shop</i>" <shop@example.invalid>', "Booking", "me@example.invalid"
    message.set_content(plain)
    if html:
        message.add_alternative(html, subtype="html")
    for name, size in files:
        message.add_attachment(b"x" * size, maintype="application", subtype="pdf", filename=name)
    return message.as_bytes()


def test_forwarded_mail_shows_the_original(browser):
    html = _forward(browser, _original("Hello <b>,\n\nTable for two", files=[("a.pdf", 10), ("b.pdf", 2_340_000)]))
    assert "<pre>Hello &lt;b&gt;,\n\nTable for two" in html and "&lt;i&gt;shop" in html and "<i>shop" not in html
    assert "a.pdf (application/pdf, 10 Bytes)" in html and "b.pdf (application/pdf, 2,3 MB)" in html
    assert "truncated" not in html and "&#39;text&#39;" not in html
    assert "gekürzt" not in html and "zwei verschiedene Texte" not in html


def test_forwarded_mail_warns_when_the_preview_is_not_everything(browser):
    long = _forward(browser, _original("word " * 20_000))
    assert "Der Text ist gekürzt" in long and "zwei verschiedene Texte" not in long
    two = _forward(browser, _original("Pay 900 EUR", "<p>Pay 90 EUR</p>"))
    assert "zwei verschiedene Texte" in two and "Pay 900 EUR" in two and "Pay 90 EUR" in two


def test_rules_apply_to_the_running_server(browser):
    browser.post("/rules", {**RULES, "forwarding": "on"})
    policy = browser.store.load().security
    assert policy.trusted_recipients == ["A@example.invalid", "b@example.invalid"]
    assert policy.hourly_limit == 7 and policy.approval_for_all is False
    assert "prepare_forward" in _names(browser.harness)
    browser.post("/rules", RULES)
    assert "prepare_forward" not in _names(browser.harness)


@pytest.mark.parametrize("change, hint", [
    ({"hourly_limit": "0"}, "Mails pro Stunde"), ({"daily_limit": "many"}, "Mails pro Tag"),
    ({"trusted_recipients": "not-an-address"}, "not-an-address"), ({"trusted_recipients": "a@b@c"}, "a@b@c"),
    ({"forwarding": "on", "max_age_hours": "999"}, "Zeitraum"),
])
def test_invalid_rules_change_nothing(browser, change, hint):
    before = browser.store.revision()
    assert browser.post("/rules", {**RULES, **change}).status_code == 303
    kind, text = browser.messages()[0]
    assert kind == "error" and hint in text and browser.store.revision() == before


def test_forwarding_needs_approval_for_unknown_recipients(browser):
    rules = {key: value for key, value in RULES.items() if key != "approval_for_untrusted"}
    browser.post("/rules", {**rules, "forwarding": "on"})
    assert browser.messages()[0][0] == "error" and browser.store.active == browser.store.mounted


def test_stale_form_cannot_overwrite_newer_settings(browser):
    old = browser.fields("/rules")
    browser.post("/rules", RULES)
    browser.http.post("/rules", data={**old, **RULES, "hourly_limit": "99"}, headers={"Origin": BASE})
    assert browser.store.load().security.hourly_limit == 7


def test_new_password_is_stored_but_never_shown(browser):
    browser.post("/servers", {**SERVERS, "imap_password": "  new secret ü ", "smtp_password": ""})
    settings = browser.store.load()
    assert open(settings.imap.password_file, encoding="utf-8").read() == "  new secret ü "
    assert settings.smtp.password_file.endswith("smtp-password")
    pages = "".join(browser.page(path) for path in ("/", "/servers", "/access", "/history"))
    assert "new secret" not in pages and settings.imap.password_file not in pages
    first = settings.imap.password_file
    browser.post("/servers", {**SERVERS, "imap_password": "second"})
    assert browser.store.load().imap.password_file != first and _files(browser, 1)


def test_replaced_password_stays_until_running_requests_finish(browser):
    browser.post("/servers", {**SERVERS, "imap_password": "first"})
    old = Path(browser.store.load().imap.password_file)
    release, entered = threading.Event(), threading.Event()

    async def slow(_request):
        entered.set()
        await asyncio.to_thread(release.wait, 10)
        return PlainTextResponse(old.read_text())

    browser.runtime._slot.app.add_route("/slow", slow)
    running = browser.harness.request("GET", "/slow")
    assert entered.wait(10)
    browser.post("/servers", {**SERVERS, "imap_password": "second"})
    browser.post("/servers", {**SERVERS, "imap_password": "third"})
    assert old.exists()
    release.set()
    assert running.result(10).text == "first"
    assert _files(browser, 1) and not old.exists()


@pytest.mark.parametrize("change", [
    {"smtp_host": "attacker.example.invalid"}, {"imap_host": "attacker.example.invalid"},
    {"smtp_port": "2525"}, {"imap_username": "other@example.invalid"},
])
def test_stored_password_is_never_reused_for_another_server(browser, change):
    browser.post("/servers", {**SERVERS, **change})
    assert browser.messages()[0][0] == "error" and browser.store.active == browser.store.mounted
    assert list(browser.store.files.iterdir()) == []


def test_draft_mode_removes_sending_and_the_queue(browser):
    servers = {key: value for key, value in SERVERS.items() if key != "send_mode"}
    browser.post("/servers", servers)
    assert "prepare_email" not in _names(browser.harness)
    assert browser.http.get("/queue").status_code == 500 and "Nur Entwürfe" in browser.page("/")


def test_direct_token_is_shown_once_and_replaces_the_old_one(browser):
    response = browser.post("/access/token", form="/access")
    token = re.search(r"<pre>([^<]+)</pre>", response.text)[1]
    assert "prepare_email" in _names(browser.harness, token) and _names(browser.harness) == 401
    assert token not in browser.page("/access")


def test_reset_returns_to_the_mounted_file(browser):
    browser.post("/access/token", form="/access")
    browser.post("/access/reset", form="/access")
    assert browser.store.active == browser.store.mounted and _files(browser, 0)
    assert "prepare_email" in _names(browser.harness)


def test_damaged_settings_can_be_reset_in_the_console(browser):
    browser.post("/rules", RULES)
    browser.store.managed.write_text("version: 9")
    assert browser.http.get("/rules").status_code == 500
    browser.post("/access/reset", form="/access")
    assert "Regeln" in browser.page("/rules")


def _certificate(email="sender@example.invalid", days=100):
    now = datetime.now(timezone.utc)

    def name(text):
        return x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, text)])

    ca_key, key = (ec.generate_private_key(ec.SECP256R1()) for _ in range(2))

    def build(subject, public, start, end):
        return (x509.CertificateBuilder().subject_name(name(subject)).issuer_name(name("Test CA"))
                .public_key(public).serial_number(x509.random_serial_number())
                .not_valid_before(start).not_valid_after(end))

    start = now - timedelta(days=200)
    ca = (build("Test CA", ca_key.public_key(), start, now + timedelta(days=900))
          .add_extension(x509.BasicConstraints(ca=True, path_length=None), True)
          .add_extension(x509.SubjectKeyIdentifier.from_public_key(ca_key.public_key()), False)
          .sign(ca_key, hashes.SHA256()))
    leaf = (build("Sender", key.public_key(), start, now + timedelta(days=days))
            .add_extension(x509.SubjectAlternativeName([x509.RFC822Name(email)]), False)
            .add_extension(x509.ExtendedKeyUsage([ExtendedKeyUsageOID.EMAIL_PROTECTION]), False)
            .add_extension(x509.AuthorityKeyIdentifier.from_issuer_public_key(ca_key.public_key()), False)
            .sign(ca_key, hashes.SHA256()))
    archive = pkcs12.serialize_key_and_certificates(
        b"sender", key, leaf, None, serialization.BestAvailableEncryption(b"p12 secret"))
    return archive, ca.public_bytes(serialization.Encoding.PEM)


def _upload(browser, archive, bundle, password="p12 secret"):
    files = {"certificate": ("mail.p12", archive)}
    if bundle:
        files["trust_bundle_file"] = ("ca.pem", bundle)
    return browser.post("/identities/fixture/certificate", {"certificate_password": password},
                        form="/identities/fixture", files=files)


def test_certificate_is_checked_before_it_is_used(browser):
    archive, bundle = _certificate()
    for args in ((archive, bundle, "wrong"), (archive, None), (b"no certificate", bundle),
                 _certificate("other@example.invalid"), _certificate(days=-1), (archive, b"no pem")):
        _upload(browser, *args)
        assert browser.messages()[0][0] == "error"
        assert browser.store.active == browser.store.mounted and list(browser.store.files.iterdir()) == []
    _upload(browser, archive, bundle)
    assert browser.messages()[0][0] == "ok"
    signing = browser.store.load().identities["fixture"].signing
    assert open(signing.certificate_file, "rb").read() == archive
    html = browser.page("/identities/fixture")
    assert "einsatzbereit" in html and "nicht einsatzbereit" not in html and "p12 secret" not in html


def test_identity_stays_consistent_with_its_certificate(browser):
    _upload(browser, *_certificate())
    browser.messages()
    browser.post("/identities/fixture", {"name": "New", "email": "other@example.invalid", "signature": ""})
    assert browser.messages()[0][0] == "error"
    browser.post("/identities/fixture", {"name": "New", "email": "sender@example.invalid", "signature": "Best\r\nMe"})
    identity = browser.store.load().identities["fixture"]
    assert identity.name == "New" and identity.signature == "Best\nMe" and identity.signing
    browser.post("/identities/fixture/certificate/remove", form="/identities/fixture")
    assert browser.store.load().identities["fixture"].signing is None and _files(browser, 0)


def test_identities_can_be_added_and_removed(browser):
    browser.post("/identities", {"id": "work", "name": "Work", "email": "work@example.invalid"})
    browser.post("/identities", {"id": "../x", "name": "X", "email": "x@example.invalid"})
    browser.post("/identities", {"id": "bad", "name": "Bad", "email": "nope"})
    assert set(browser.store.load().identities) == {"fixture", "work"}
    browser.post("/identities/fixture/remove", form="/identities/fixture")
    assert "fixture" in browser.store.load().identities
    browser.post("/identities/work", {"name": "Work", "email": "work@example.invalid", "signature": "", "default": "on"})
    browser.post("/identities/fixture/remove", form="/identities/fixture")
    assert set(browser.store.load().identities) == {"work"}


def test_password_change_ends_other_sessions(browser):
    other = TestClient(browser.http.app, base_url=BASE, follow_redirects=False)
    other.post("/login", data={"password": PASSWORD}, headers={"Origin": BASE})
    assert other.get("/").status_code == 200
    browser.post("/access/password", {"current": PASSWORD, "password": "a new long password", "repeat": "a new long password"}, form="/access")
    assert browser.page("/") and other.get("/").status_code == 303
    browser.post("/logout", form="/access")
    assert browser.http.get("/").status_code == 303


def test_unexpected_errors_do_not_reveal_values(browser, monkeypatch, caplog):
    def broken(*args):
        raise RuntimeError("secret-value")

    monkeypatch.setattr(browser.runtime, "apply", broken)
    browser.post("/rules", RULES)
    assert "secret-value" not in browser.page("/access") + caplog.text


def test_console_is_off_unless_enabled(monkeypatch):
    monkeypatch.delenv("MAIL_SENDER_CONSOLE", raising=False)
    assert container_server.console_enabled() is False
    monkeypatch.setenv("MAIL_SENDER_CONSOLE", "true")
    assert container_server.console_enabled() is True
    monkeypatch.setenv("MAIL_SENDER_CONSOLE", "maybe")
    with pytest.raises(ValueError):
        container_server.console_enabled()


def test_body_limit_counts_received_bytes_not_the_declared_length(browser):
    """uvicorn accepts a chunked body together with a small Content-Length."""
    server = uvicorn.Server(uvicorn.Config(browser.http.app, host="127.0.0.1", port=0, lifespan="off", log_level="error"))
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    while not server.started:
        time.sleep(0.01)
    host = "127.0.0.1:%d" % server.servers[0].sockets[0].getsockname()[1]
    try:
        with socket.create_connection(host.split(":"), timeout=10) as client:
            client.sendall((f"POST /login HTTP/1.1\r\nHost: {host}\r\nOrigin: https://{host}\r\nContent-Length: 10\r\n"
                            "Content-Type: multipart/form-data; boundary=b\r\nTransfer-Encoding: chunked\r\n\r\n").encode())
            part = b'--b\r\nContent-Disposition: form-data; name="file"; filename="x"\r\n\r\n'
            client.sendall(b"%x\r\n%s\r\n" % (len(part), part))
            chunk = b"10000\r\n" + b"x" * 0x10000 + b"\r\n"
            try:
                for _ in range(48):
                    client.sendall(chunk)
                client.sendall(b"9\r\n\r\n--b--\r\n\r\n0\r\n\r\n")
            except OSError:
                pass  # The server may close the connection early.
            assert b" 413 " in client.recv(100)
    finally:
        server.should_exit = True
        thread.join(10)


def _status(browser, token=None, **headers):
    if token:
        headers["Authorization"] = f"Bearer {token}"
    return browser.http.get("/status/v1", headers=headers)


def _status_token(browser):
    response = browser.post("/access/status-token", form="/access")
    return re.search(r"<pre>([^<]+)</pre>", response.text)[1]


def test_status_is_off_until_a_token_exists_and_after_it_is_removed(browser):
    assert _status(browser, "guess").status_code == 404
    first = _status_token(browser)
    assert first not in browser.page("/access")
    assert all(first.encode() not in path.read_bytes() for path in browser.store.root.iterdir() if path.is_file())
    second = _status_token(browser)
    assert _status(browser, first).status_code == 401 and _status(browser, second).status_code == 200
    # A session in the browser does not replace the token.
    assert _status(browser).status_code == 401
    browser.post("/access/status-token/remove", form="/access")
    assert browser.messages()[0][0] == "ok"
    assert _status(browser, second).status_code == 404


def test_status_token_opens_nothing_else(browser):
    token = _status_token(browser)
    assert _names(browser.harness, token) == 401
    browser.http.cookies.clear()
    header = {"Authorization": f"Bearer {token}"}
    for path in ("/", "/queue", "/access", "/history"):
        assert browser.http.get(path, headers=header).headers["location"] == "/login"
    assert browser.http.post("/status/v1", headers={**header, "Origin": BASE}, data={}).status_code == 405


def test_status_counts_without_naming_anything(browser):
    token = _status_token(browser)
    report = _status(browser, token).json()
    assert set(report) == {"schema", "state", "text", "values", "updated"}
    assert report["values"] == {"awaiting_approval": 0, "sent_24h": 0, "unclear_24h": 0}
    rid, _ = _mail(browser)
    response = _status(browser, token)
    assert response.json()["state"] == "warning" and response.json()["text"] == "1 Mail wartet auf Freigabe"
    assert response.json()["values"]["awaiting_approval"] == 1
    for private in ("example.invalid", "Dinner", "Hello", rid, "fixture"):
        assert private not in response.text


def test_status_separates_sent_from_unclear(browser):
    from audit import execute_once

    token = _status_token(browser)
    for status in ("accepted", "partially_accepted", "not_sent", "delivery_unknown", "processing_or_unknown"):
        execute_once(browser.config, str(uuid4()), {"n": status}, lambda status=status: {"status": status})
    report = _status(browser, token).json()
    assert report["values"] == {"awaiting_approval": 0, "sent_24h": 2, "unclear_24h": 2}
    assert report["state"] == "warning" and "unklar" in report["text"]


def test_status_counts_a_send_that_ended_before_it_was_recorded(browser, monkeypatch):
    token = _status_token(browser)
    rid, digest = _mail(browser)
    gate.approve(browser.config, rid, digest)

    def killed(*args):
        raise RuntimeError("The process ended here")

    monkeypatch.setattr(gate, "execute_once", killed)
    assert gate.dispatch(browser.config, rid, lambda **message: None)["status"] == "processing_or_unknown"
    report = _status(browser, token).json()
    assert report["values"] == {"awaiting_approval": 0, "sent_24h": 0, "unclear_24h": 1}
    assert report["state"] == "warning" and "unklar" in report["text"]


def test_status_reports_that_the_mail_service_did_not_start(browser):
    token = _status_token(browser)
    browser.runtime.error = "Password file /private/smtp is missing."
    response = _status(browser, token)
    assert (response.json()["state"], response.json()["values"]) == ("error", {})
    assert "private" not in response.text


def test_status_in_draft_mode_and_with_damaged_settings(browser):
    token = _status_token(browser)
    browser.post("/servers", {key: value for key, value in SERVERS.items() if key != "send_mode"})
    report = _status(browser, token).json()
    assert (report["state"], report["values"]) == ("ok", {})
    browser.store.managed.write_text("version: [")
    report = _status(browser, token).json()
    assert (report["state"], report["values"]) == ("error", {})


def test_status_reports_the_certificate(browser, tmp_path):
    from status_report import report as build

    settings = browser.store.load()
    now = datetime.now(timezone.utc)
    key = ec.generate_private_key(ec.SECP256R1())
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "Fixture")])

    def signed(days):
        cert = (x509.CertificateBuilder().subject_name(name).issuer_name(name).public_key(key.public_key())
                .serial_number(1).not_valid_before(now - timedelta(days=90)).not_valid_after(now + timedelta(days=days))
                .sign(key, hashes.SHA256()))
        (tmp_path / "s.p12").write_bytes(pkcs12.serialize_key_and_certificates(
            b"f", key, cert, None, serialization.BestAvailableEncryption(b"pw")))
        (tmp_path / "pw").write_bytes(b"pw\n")
        raw = settings.model_dump()
        raw["identities"]["fixture"]["signing"] = {
            "certificate_file": str(tmp_path / "s.p12"), "password_file": str(tmp_path / "pw")}
        return type(settings).model_validate(raw)

    assert build(signed(200))["values"]["certificate_days"] in (199, 200)
    assert "läuft bald ab" in build(signed(20))["text"]
    assert "abgelaufen" in build(signed(-2))["text"]
    unreadable = signed(200)
    (tmp_path / "pw").write_bytes(b"wrong")
    assert "nicht lesbar" in build(unreadable)["text"]
