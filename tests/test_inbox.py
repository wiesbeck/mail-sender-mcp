import imaplib
import re
from datetime import datetime, timedelta, timezone

import pytest

import inbox

NOW = datetime(2026, 12, 27, 20, 0, tzinfo=timezone.utc)


def mail(subject="Reservierung", sender="Adler <info@adler.example.invalid>"):
    return f"From: {sender}\r\nSubject: {subject}\r\n\r\nText\r\n".encode()


class FakeIMAP:
    def __init__(self, messages=None, *, attributes_last=False, size=None):
        self.messages = {
            uid: (NOW - age, raw) for uid, (age, raw) in (messages or {}).items()
        }
        self.attributes_last = attributes_last
        self.size = size
        self.fail = None
        self.selected = None
        self.commands = []
        self.logged_out = False

    def login(self, username, password):
        if self.fail == "login":
            raise imaplib.IMAP4.error("private server text")
        return "OK", []

    def select(self, folder, readonly=False):
        self.selected = (folder, readonly)
        return ("NO" if self.fail == "select" else "OK"), [b"1"]

    def response(self, code):
        return code, [b"777"]

    def logout(self):
        self.logged_out = True

    def uid(self, command, *args):
        self.commands.append((command, *args))
        if command == "SEARCH":
            if self.fail == "search":
                return "NO", [b"failure"]
            return "OK", [" ".join(map(str, sorted(self.messages))).encode()]
        uids, items = args
        response = []
        for uid in map(int, uids.split(",")):
            if uid not in self.messages:
                continue
            received, raw = self.messages[uid]
            local = received.astimezone(timezone(timedelta(hours=1)))
            attributes = f'UID {uid} INTERNALDATE "{local:%d-%b-%Y %H:%M:%S %z}"'
            if "RFC822.SIZE" in items:
                size = len(raw) if self.size is None else self.size
                response.append(f"{uid} ({attributes} RFC822.SIZE {size})".encode())
                continue
            literal = raw if "BODY.PEEK[]" in items else raw.split(b"\r\n\r\n")[0] + b"\r\n\r\n"
            if self.attributes_last:
                response += [(f"{uid} (BODY[X] {{{len(literal)}}}".encode(), literal), f" {attributes})".encode()]
            else:
                response += [(f"{uid} ({attributes} BODY[X] {{{len(literal)}}}".encode(), literal), b")"]
        return "OK", response or [None]

    @property
    def fetches(self):
        return [command for command in self.commands if command[0] == "FETCH"]


@pytest.fixture
def connect(monkeypatch, tmp_path):
    password = tmp_path / "password"
    password.write_text("secret\n")

    def use(imap):
        monkeypatch.setattr(inbox.imaplib, "IMAP4_SSL", lambda *a, **k: imap)
        return {
            "imap": {"host": "imap.example.invalid", "port": 993, "timeout": 5,
                     "username": "sender", "password_file": str(password)},
            "forwarding": {"folder": "Buchungen", "max_age_hours": 24},
        }

    return use


def refs(result):
    return [message["message_ref"] for message in result["messages"]]


def test_lists_newest_first_without_changing_mailbox(connect):
    imap = FakeIMAP({5: (timedelta(minutes=5), mail()), 6: (timedelta(minutes=30), mail("Andere"))})
    result = inbox.find_recent(connect(imap), now=NOW)

    assert result == {
        "status": "ok",
        "truncated": False,
        "messages": [
            {"message_ref": "777:5", "from": "Adler <info@adler.example.invalid>",
             "subject": "Reservierung", "received_utc": "2026-12-27T19:55:00+00:00"},
            {"message_ref": "777:6", "from": "Adler <info@adler.example.invalid>",
             "subject": "Andere", "received_utc": "2026-12-27T19:30:00+00:00"},
        ],
    }
    assert imap.selected == ('"Buchungen"', True)
    assert {command[0] for command in imap.commands} == {"SEARCH", "FETCH"}
    for fetch in imap.fetches:
        assert "BODY.PEEK[" in fetch[2]
        assert not re.search(r"BODY\[|RFC822\b(?!\.SIZE)", fetch[2])
    assert imap.logged_out


def test_applies_exact_time_limit(connect):
    imap = FakeIMAP({1: (timedelta(minutes=119), mail()), 2: (timedelta(minutes=121), mail())})
    assert refs(inbox.find_recent(connect(imap), hours=2, now=NOW)) == ["777:1"]


def test_since_covers_timezone_boundary(connect):
    imap = FakeIMAP()
    now = datetime(2027, 1, 1, 1, 0, tzinfo=timezone.utc)
    assert inbox.find_recent(connect(imap), hours=2, now=now)["messages"] == []
    assert imap.commands[0] == ("SEARCH", None, "SINCE", "30-Dec-2026")


def test_filters_decoded_headers(connect):
    imap = FakeIMAP({
        1: (timedelta(minutes=1), mail("=?utf-8?q?Best=C3=A4tigung?=")),
        2: (timedelta(minutes=2), mail("Rechnung")),
        3: (timedelta(minutes=3), mail("Ihre BESTÄTIGUNG", "Hotel <info@hotel.example.invalid>")),
    })
    config = connect(imap)
    assert refs(inbox.find_recent(config, subject="bestätigung", now=NOW)) == ["777:1", "777:3"]
    assert refs(inbox.find_recent(config, subject="bestätigung", sender="HOTEL", now=NOW)) == ["777:3"]


def test_reads_internaldate_after_literal(connect):
    imap = FakeIMAP({5: (timedelta(minutes=5), mail()), 6: (timedelta(hours=5), mail())}, attributes_last=True)
    assert refs(inbox.find_recent(connect(imap), now=NOW)) == ["777:5"]


def test_limits_results(connect):
    imap = FakeIMAP({uid: (timedelta(minutes=1), mail()) for uid in range(1, 22)})
    result = inbox.find_recent(connect(imap), now=NOW)
    assert len(result["messages"]) == 20 and result["truncated"] is True

    imap = FakeIMAP({uid: (timedelta(minutes=1), mail("x" if uid > 1 else "ziel")) for uid in range(1, 202)})
    result = inbox.find_recent(connect(imap), subject="ziel", now=NOW)
    assert result == {"status": "ok", "messages": [], "truncated": True}
    fetched = [uid for fetch in imap.fetches for uid in fetch[1].split(",")]
    assert sorted(map(int, fetched)) == list(range(2, 202))


def test_missing_headers_become_empty_strings(connect):
    imap = FakeIMAP({1: (timedelta(minutes=1), b"X-Other: 1\r\n\r\nText")})
    message = inbox.find_recent(connect(imap), now=NOW)["messages"][0]
    assert message["from"] == message["subject"] == ""


@pytest.mark.parametrize("hours", [0, 25])
def test_hours_outside_configured_age_is_rejected(connect, hours):
    with pytest.raises(ValueError):
        inbox.find_recent(connect(FakeIMAP()), hours=hours, now=NOW)


@pytest.mark.parametrize("step", ["login", "select", "search"])
def test_search_failure_is_not_an_empty_result(connect, step):
    imap = FakeIMAP()
    imap.fail = step
    with pytest.raises(inbox.InboxError, match="^inbox_unavailable$"):
        inbox.find_recent(connect(imap), now=NOW)
    assert imap.logged_out


def test_fetch_returns_exact_bytes(connect):
    raw = mail() + bytes(range(256))
    imap = FakeIMAP({5: (timedelta(hours=1), raw)})
    assert inbox.fetch_message(connect(imap), "777:5", now=NOW) == raw
    assert imap.selected == ('"Buchungen"', True)
    assert "BODY.PEEK[]" in imap.fetches[-1][2]


@pytest.mark.parametrize("ref", ["", "5", "777:0", "777:5,6", "777:*", "777:5 ", "777:12345678901"])
def test_fetch_rejects_malformed_reference(connect, ref):
    imap = FakeIMAP({5: (timedelta(hours=1), mail())})
    with pytest.raises(ValueError):
        inbox.fetch_message(connect(imap), ref, now=NOW)
    assert imap.commands == []


@pytest.mark.parametrize("ref", ["778:5", "777:6"])
def test_fetch_reports_missing_source(connect, ref):
    imap = FakeIMAP({5: (timedelta(hours=1), mail())})
    with pytest.raises(inbox.InboxError, match="^source_unavailable$"):
        inbox.fetch_message(connect(imap), ref, now=NOW)


def test_fetch_checks_age_and_size_before_body(connect):
    old = FakeIMAP({5: (timedelta(hours=25), mail())})
    config = connect(old)
    with pytest.raises(inbox.InboxError, match="^source_too_old$"):
        inbox.fetch_message(config, "777:5", now=NOW)
    assert all("BODY" not in fetch[2] for fetch in old.fetches)
    assert inbox.fetch_message(config, "777:5", check_age=False, now=NOW) == mail()

    large = FakeIMAP({5: (timedelta(hours=1), mail())}, size=10 * 1024 * 1024 + 1)
    with pytest.raises(inbox.InboxError, match="^source_too_large$"):
        inbox.fetch_message(connect(large), "777:5", now=NOW)
    assert all("BODY" not in fetch[2] for fetch in large.fetches)
