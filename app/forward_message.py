"""Build a forward from the source of an untrusted original message."""

import mimetypes
import re
from email import policy
from email.message import EmailMessage
from email.parser import BytesParser
from html import escape
from html.parser import HTMLParser
from pathlib import PurePath
from typing import NamedTuple
from urllib.parse import unquote

from message_body import clean_text, header_text

_MAX_EXCERPT = 2000
_FORWARD_PREFIX = re.compile(r"(?:fwd?|wg)\s*:", re.IGNORECASE)
_BODY_TAG = re.compile(r"<body\b[^>]*>", re.IGNORECASE)
_MIME_TOKEN = re.compile(r"[A-Za-z0-9!#$%&'*+.^_`|~-]{1,127}")
_ENCRYPTED = {"application/pkcs7-mime", "application/x-pkcs7-mime", "multipart/encrypted"}
_SIGNATURES = {"application/pkcs7-signature", "application/x-pkcs7-signature", "application/pgp-signature"}
_REDUNDANT = {"text/x-amp-html", "text/watch-html"}
_SOURCE_POLICY = policy.SMTP.clone(refold_source="none")


class ForwardError(ValueError):
    """The original message cannot be forwarded."""


class _File(NamedTuple):
    filename: str
    maintype: str
    subtype: str
    charset: str | None
    data: bytes


class _Source(NamedTuple):
    original: dict
    plain: str
    html: str | None
    related: list  # (Content-ID, _File) for images used by the HTML body
    attachments: list


class _VisibleText(HTMLParser):
    _HIDDEN = {"script", "style", "title"}
    _BREAKS = {"address", "article", "blockquote", "br", "div", "footer", "h1", "h2", "h3", "h4", "h5",
               "h6", "header", "hr", "li", "p", "section", "table", "tr"}

    def __init__(self):
        super().__init__()
        self.hidden = 0
        self.chunks = []

    def handle_starttag(self, tag, attrs):
        if tag in self._HIDDEN:
            self.hidden += 1
        elif tag in self._BREAKS:
            self.chunks.append("\n")
        elif tag in {"td", "th"}:
            self.chunks.append(" ")

    def handle_endtag(self, tag):
        if tag in self._HIDDEN:
            self.hidden = max(0, self.hidden - 1)
        elif tag in self._BREAKS:
            self.chunks.append("\n")

    def handle_data(self, data):
        if not self.hidden:
            self.chunks.append(re.sub(r"\s+", " ", data))


def _visible_text(html):
    parser = _VisibleText()
    parser.feed(html)
    parser.close()
    lines = (" ".join(line.split()) for line in "".join(parser.chunks).split("\n"))
    return "\n".join(line for line in lines if line)


def _find_bodies(part):
    """Return the (plain, html) parts that represent the same visible body."""
    content_type = part.get_content_type()
    if part.is_multipart() and part.get_content_maintype() == "multipart":
        children = list(part.iter_parts())
        if content_type == "multipart/alternative":
            found = [_find_bodies(child) for child in children]
            return tuple(next((pair[i] for pair in found if pair[i] is not None), None) for i in (0, 1))
        for child in children[:1] if content_type == "multipart/related" else children:
            bodies = _find_bodies(child)
            if any(body is not None for body in bodies):
                return bodies
    elif not part.is_attachment():
        if content_type == "text/plain":
            return part, None
        if content_type == "text/html":
            return None, part
    return None, None


def _leaves(part):
    if part.is_multipart() and part.get_content_maintype() == "multipart":
        for child in part.iter_parts():
            yield from _leaves(child)
    else:
        yield part


def _decode(part):
    data = part.get_payload(decode=True) or b""
    for charset in (part.get_content_charset() or "utf-8", "utf-8"):
        try:
            value = data.decode(charset)
            break
        except (LookupError, ValueError):
            continue
    else:
        value = data.decode("cp1252", "replace")
    value = value.encode("utf-8", "replace").decode("utf-8")
    return value.replace("\r\n", "\n").replace("\r", "\n")


def _file(part, number):
    content_type = part.get_content_type()
    if part.is_multipart():  # message/rfc822 and similar containers
        data = b"".join(item.as_bytes(policy=_SOURCE_POLICY) for item in part.get_payload())
    else:
        data = part.get_payload(decode=True) or b""

    if content_type == "text/calendar":
        fallback = "invitation.ics"
    else:
        extension = ".eml" if content_type == "message/rfc822" else mimetypes.guess_extension(content_type)
        fallback = f"attachment-{number}{extension or '.bin'}"
    try:
        filename = part.get_filename() or ""
    except Exception:  # The email package raises varied errors for malformed headers.
        filename = ""
    filename = re.sub(r"[/\\]", "_", clean_text(filename, limit=1000)).strip(" .")
    if len(filename) > 150:
        suffix = PurePath(filename).suffix[:10]
        filename = filename[:150 - len(suffix)] + suffix

    maintype, _, subtype = content_type.partition("/")
    if maintype in {"message", "multipart"} or not (_MIME_TOKEN.fullmatch(maintype) and _MIME_TOKEN.fullmatch(subtype)):
        maintype, subtype = "application", "octet-stream"
    charset = part.get_content_charset() if maintype == "text" else None
    if charset is not None and not _MIME_TOKEN.fullmatch(charset):
        charset = None
    return _File(filename or fallback, maintype, subtype, charset, data)


def _parse(raw):
    message = BytesParser(policy=policy.default).parsebytes(raw)
    if message.get_content_type() in _ENCRYPTED:
        raise ForwardError("Encrypted or opaque-signed messages cannot be forwarded")
    plain_part, html_part = _find_bodies(message)
    plain = _decode(plain_part) if plain_part is not None else ""
    html = _decode(html_part) if html_part is not None else None
    if html is not None and not plain.strip():
        plain = _visible_text(html)

    references = unquote(html or "")
    related, attachments = [], []
    for part in _leaves(message):
        if part is plain_part or part is html_part or part.get_content_type() in _SIGNATURES | _REDUNDANT:
            continue
        content_id = header_text(part, "Content-ID").strip("<> ")
        if content_id and f"cid:{content_id}" in references:
            related.append((content_id, _file(part, 0)))
        else:
            attachments.append(_file(part, len(attachments) + 1))
    original = {name.lower(): header_text(message, name) for name in ("From", "Date", "Subject", "To")}
    return _Source(original, plain, html, related, attachments)


def forward_subject(original: str) -> str:
    original = clean_text(original, limit=500)
    if _FORWARD_PREFIX.match(original):
        return original
    return f"Fwd: {original}".rstrip()[:500]


def inspect_source(raw: bytes) -> dict:
    """Describe the original for the preview."""
    source = _parse(raw)
    return {
        "original": source.original,
        "excerpt": source.plain.strip()[:_MAX_EXCERPT],
        "attachments": [
            {"filename": item.filename, "content_type": f"{item.maintype}/{item.subtype}", "size_bytes": len(item.data)}
            for item in source.attachments
        ],
    }


def fill_message(msg: EmailMessage, raw: bytes, note: str, *, cte: str) -> None:
    """Set the content of msg to the note followed by the complete original."""
    source = _parse(raw)
    block = "\n".join([
        "---------- Weitergeleitete Nachricht ----------",
        f"Von: {source.original['from']}",
        f"Datum: {source.original['date']}",
        f"Betreff: {source.original['subject']}",
        f"An: {source.original['to']}",
    ])
    intro = [section for section in (note.rstrip("\r\n"), block) if section]
    msg.set_content("\n\n".join([*intro, source.plain]), cte=cte)
    if source.html is not None:
        intro_html = "".join(
            f"<div>{'<br>'.join(escape(line) for line in section.splitlines())}</div><br>" for section in intro
        )
        # Templates may repeat <body> in conditional comments. The last one is the regular body.
        body_tags = list(_BODY_TAG.finditer(source.html))
        position = body_tags[-1].end() if body_tags else 0
        msg.add_alternative(source.html[:position] + intro_html + source.html[position:], subtype="html", cte=cte)
        html_part = msg.get_body(("html",))
        for content_id, item in source.related:
            html_part.add_related(
                item.data, item.maintype, item.subtype, cid=f"<{content_id}>",
                filename=item.filename, disposition="inline",
            )
    for item in source.attachments:
        msg.add_attachment(
            item.data, maintype=item.maintype, subtype=item.subtype, filename=item.filename,
            params={"charset": item.charset} if item.charset else None,
        )
