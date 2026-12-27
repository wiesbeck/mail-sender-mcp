import imap_store


MESSAGE_ID = "<draft@example.invalid>"


class FakeIMAP:
    def __init__(self, *, search_uids=b"9", headers=None, fetch_status="OK"):
        self.search_uids = search_uids
        self.headers = headers or {}
        self.fetch_status = fetch_status
        self.selected = None
        self.fetches = []
        self.logged_out = False

    def login(self, username, password):
        return "OK", []

    def select(self, folder, readonly=False):
        self.selected = (folder, readonly)
        return "OK", [b"3"]

    def response(self, code):
        return "UIDVALIDITY", [b"777"]

    def uid(self, command, *args):
        if command == "SEARCH":
            assert args == (None, "HEADER", "Message-ID", f'"{MESSAGE_ID}"')
            return "OK", [self.search_uids]
        if command == "FETCH":
            uid, section = args
            self.fetches.append(uid)
            assert section == "(BODY.PEEK[HEADER.FIELDS (MESSAGE-ID)])"
            header = self.headers.get(uid, b"")
            return self.fetch_status, [(b"1 (BODY[HEADER.FIELDS (MESSAGE-ID)]", header)]
        raise AssertionError(command)

    def logout(self):
        self.logged_out = True
        return "BYE", []


def configure(monkeypatch, imap):
    config = {
        "host": "imap.example.invalid",
        "port": 993,
        "timeout": 10,
        "username": "fixture",
        "password_file": "/secret/password",
        "folders": {"drafts": "Saved Drafts"},
    }

    def read_text(path):
        if str(path) == "/secret/password":
            return "fixture-password"
        raise AssertionError(path)

    monkeypatch.setattr(imap_store.Path, "read_text", read_text)
    monkeypatch.setattr(imap_store.imaplib, "IMAP4_SSL", lambda *a, **k: imap)
    return config


def test_finds_one_exact_draft_without_mutating_mailbox(monkeypatch):
    imap = FakeIMAP(headers={b"9": b"Message-ID: <draft@example.invalid>\r\n\r\n"})
    config = configure(monkeypatch, imap)

    result = imap_store.find_draft(MESSAGE_ID, config=config)

    assert result == {
        "status": "saved",
        "uid": "9",
        "folder": "Saved Drafts",
        "folder_type": "drafts",
        "uid_validity": "777",
    }
    assert imap.selected == ('"Saved Drafts"', True)
    assert imap.fetches == [b"9"]
    assert imap.logged_out


def test_rejects_search_substring_that_is_not_exact_header(monkeypatch):
    imap = FakeIMAP(headers={b"9": b"Message-ID: <draft@example.invalid.extra>\r\n\r\n"})
    config = configure(monkeypatch, imap)

    assert imap_store.find_draft(MESSAGE_ID, config=config) is None


def test_rejects_multiple_exact_matches(monkeypatch):
    imap = FakeIMAP(search_uids=b"9 10", headers={
        b"9": b"Message-ID: <draft@example.invalid>\r\n\r\n",
        b"10": b"Message-ID: <draft@example.invalid>\r\n\r\n",
    })
    config = configure(monkeypatch, imap)

    assert imap_store.find_draft(MESSAGE_ID, config=config) is None


def test_returns_none_on_search_failure(monkeypatch):
    imap = FakeIMAP()
    imap.uid = lambda *args: ("NO", [b"failure"])
    config = configure(monkeypatch, imap)

    assert imap_store.find_draft(MESSAGE_ID, config=config) is None
