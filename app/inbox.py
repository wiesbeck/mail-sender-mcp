"""Read-only access to recent messages in the configured forwarding folder."""

import imaplib
import re
import ssl
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from email import policy
from email.parser import BytesParser

from imap_store import _password, _quoted
from message_body import header_text

_MAX_RESULTS = 20
_MAX_CANDIDATES = 200
_MAX_SOURCE_BYTES = 10 * 1024 * 1024
_MESSAGE_REF = re.compile(r"([1-9][0-9]{0,9}):([1-9][0-9]{0,9})")


class InboxError(RuntimeError):
    """A stable reason code without any text from the mail server."""


@contextmanager
def _open_folder(config):
    settings = config["imap"]
    imap = None
    try:
        imap = imaplib.IMAP4_SSL(
            settings["host"],
            settings["port"],
            ssl_context=ssl.create_default_context(),
            timeout=settings["timeout"],
        )
        imap.login(settings["username"], _password(settings))
        _expect_ok(imap.select(_quoted(config["forwarding"]["folder"]), readonly=True))
        _, validity = imap.response("UIDVALIDITY")
        yield imap, validity[0].decode("ascii")
    except InboxError:
        raise
    except Exception:
        raise InboxError("inbox_unavailable") from None
    finally:
        if imap is not None:
            try:
                imap.logout()
            except Exception:
                pass


def _expect_ok(response):
    status, data = response
    if status != "OK":
        raise InboxError("inbox_unavailable")
    return data


def _fetch(imap, uids, items):
    """Yield (attributes, literal) per message. Attributes may follow the literal."""
    records = []
    for item in _expect_ok(imap.uid("FETCH", uids, items)):
        if isinstance(item, tuple):
            records.append([item[0], item[1]])
        elif isinstance(item, bytes) and item[:1].isdigit():
            records.append([item, None])
        elif isinstance(item, bytes) and records:
            records[-1][0] += b" " + item
    for attributes, literal in records:
        yield attributes.decode("ascii", "replace"), literal


def _attribute(attributes, pattern):
    match = re.search(pattern, attributes)
    return match[1] if match else None


def _received(attributes):
    value = _attribute(attributes, r'INTERNALDATE "([^"]+)"')
    if value is None:
        return None
    return datetime.strptime(value.strip(), "%d-%b-%Y %H:%M:%S %z").astimezone(timezone.utc)


def find_recent(config, *, sender=None, subject=None, hours=2, now=None) -> dict:
    """List sender, subject and time of recent messages, newest first."""
    if not 1 <= hours <= config["forwarding"]["max_age_hours"]:
        raise ValueError("hours must be between 1 and the configured max_age_hours")
    oldest = (now or datetime.now(timezone.utc)).astimezone(timezone.utc) - timedelta(hours=hours)
    # SINCE compares dates in the server's timezone. The exact limit is applied below.
    since = oldest - timedelta(days=1)
    since = f"{since.day:02}-{imaplib.Months[since.month]}-{since.year}"
    found = []
    with _open_folder(config) as (imap, validity):
        data = _expect_ok(imap.uid("SEARCH", None, "SINCE", since))
        uids = sorted(map(int, (data[0] or b"").split())) if data else []
        truncated = len(uids) > _MAX_CANDIDATES
        uids = uids[-_MAX_CANDIDATES:]
        if uids:
            items = "(UID INTERNALDATE BODY.PEEK[HEADER.FIELDS (FROM SUBJECT)])"
            for attributes, literal in _fetch(imap, ",".join(map(str, uids)), items):
                uid = _attribute(attributes, r"\bUID (\d+)")
                received = _received(attributes)
                if literal is None or uid is None or received is None or received < oldest:
                    continue
                headers = BytesParser(policy=policy.default).parsebytes(literal)
                found.append((received, int(uid), header_text(headers, "From"), header_text(headers, "Subject")))
    found = [
        entry for entry in sorted(found, reverse=True)
        if (sender or "").casefold() in entry[2].casefold()
        and (subject or "").casefold() in entry[3].casefold()
    ]
    return {
        "status": "ok",
        "messages": [
            {"message_ref": f"{validity}:{uid}", "from": source, "subject": title,
             "received_utc": received.isoformat()}
            for received, uid, source, title in found[:_MAX_RESULTS]
        ],
        "truncated": truncated or len(found) > _MAX_RESULTS,
    }


def fetch_message(config, message_ref: str, *, check_age=True, now=None) -> bytes:
    """Return the unchanged source of one message without marking it as read."""
    match = _MESSAGE_REF.fullmatch(message_ref)
    if match is None:
        raise ValueError("Invalid message_ref")
    expected_validity, uid = match.groups()
    now = now or datetime.now(timezone.utc)
    with _open_folder(config) as (imap, validity):
        if validity != expected_validity:
            raise InboxError("source_unavailable")
        attributes = next(
            (text for text, _ in _fetch(imap, uid, "(UID INTERNALDATE RFC822.SIZE)")
             if _attribute(text, r"\bUID (\d+)") == uid),
            None,
        )
        if attributes is None:
            raise InboxError("source_unavailable")
        if check_age:
            received = _received(attributes)
            if received is None or received < now - timedelta(hours=config["forwarding"]["max_age_hours"]):
                raise InboxError("source_too_old")
        size = _attribute(attributes, r"RFC822\.SIZE (\d+)")
        if size is None or int(size) > _MAX_SOURCE_BYTES:
            raise InboxError("source_too_large")
        raw = next(
            (literal for text, literal in _fetch(imap, uid, "(UID BODY.PEEK[])")
             if literal is not None and _attribute(text, r"\bUID (\d+)") == uid),
            None,
        )
        if raw is None:
            raise InboxError("source_unavailable")
        if len(raw) > _MAX_SOURCE_BYTES:
            raise InboxError("source_too_large")
        return raw
