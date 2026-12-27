"""Build a forward from the source of an untrusted original message."""

import codecs
import mimetypes
import re
from email import policy
from email.message import EmailMessage
from email.parser import BytesParser
from html import escape, unescape
from html.parser import HTMLParser
from pathlib import PurePath
from typing import NamedTuple
from urllib.parse import unquote

from message_body import clean_text, header_text

_MAX_EXCERPT = 2000
_FORWARD_PREFIX = re.compile(r"(?:fwd?|wg)\s*:", re.IGNORECASE)
_BODY_TAG = re.compile(r"<body\b[^<>]*>", re.IGNORECASE)
_COMMENT = re.compile(r"<!--.*?(?:-->|\Z)", re.DOTALL)
_CONTENT_ID = re.compile(r"""cid:([^"'\s<>()]+)""", re.IGNORECASE)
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
    related: list  # (Content-ID, _File) for images shown in the HTML body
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


def _normalize_lines(text):
    text = "\n".join(line.rstrip() for line in text.split("\n"))
    return re.sub(r"\n{3,}", "\n\n", text).strip()


def _visible_text(html):
    parser = _VisibleText()
    parser.feed(html)
    parser.close()
    lines = (" ".join(line.split()) for line in "".join(parser.chunks).split("\n"))
    return "\n".join(line for line in lines if line)


def _is_container(part):
    return part.is_multipart() and part.get_content_maintype() == "multipart" and not part.is_attachment()


def _render(part):
    """Return (plain, html, used parts) for everything a mail client shows inline."""
    content_type = part.get_content_type()
    if _is_container(part):
        children = list(part.iter_parts())
        if content_type == "multipart/related":
            start = part.get_param("start")
            root = next((child for child in children if start and header_text(child, "Content-ID") == start), None)
            return _render(root or children[0]) if children else (None, None, [])
        rendered = [_render(child) for child in children]
        if content_type == "multipart/alternative":
            plain = next((item for item in rendered if item[0] is not None and item[1] is None), (None, None, []))
            html = next((item for item in reversed(rendered) if item[1] is not None), (None, None, []))
            return plain[0] if plain[0] is not None else html[0], html[1], [*plain[2], *html[2]]
        shown = [item for item in rendered if item[0] is not None or item[1] is not None]
        used = [item for _, _, parts in shown for item in parts]
        if len(shown) == 1:
            return *shown[0][:2], used
        if shown:
            plain = "\n\n".join(_visible_text(html) if text is None else text for text, html, _ in shown)
            if all(html is None for _, html, _ in shown):
                return plain, None, used
            return plain, "\n".join(_as_html(text) if html is None else html for text, html, _ in shown), used
    elif not part.is_attachment() and not _filename(part):
        if content_type == "text/plain":
            return _decode(part), None, [part]
        if content_type == "text/html":
            return None, _decode(part), [part]
    return None, None, []


def _as_html(text):
    return f"<div>{'<br>'.join(escape(line) for line in text.splitlines())}</div>"


def _leaves(part):
    if _is_container(part):
        for child in part.iter_parts():
            if part.get_content_type() == "multipart/signed" and child.get_content_type() in _SIGNATURES:
                continue  # It would not match the forwarded content.
            yield from _leaves(child)
    else:
        yield part


def _decode(part):
    data = part.get_payload(decode=True) or b""
    try:
        charset = codecs.lookup(part.get_content_charset() or "ascii").name
        # Mail clients read Latin-1 as its superset Windows-1252.
        charset = "cp1252" if charset == "iso8859-1" else charset
        text = None if charset == "ascii" else data.decode(charset, "replace")
    except (LookupError, ValueError):
        text = None
    if text is None:
        try:
            text = data.decode("utf-8")
        except UnicodeDecodeError:
            text = data.decode("cp1252", "replace")
    text = text.encode("utf-8", "replace").decode("utf-8")
    return text.replace("\r\n", "\n").replace("\r", "\n")


def _filename(part):
    try:
        name = part.get_filename() or ""
    except Exception:  # The email package raises varied errors for malformed headers.
        return ""
    name = re.sub(r"[/\\]", "_", clean_text(name, limit=1000)).strip(" .")
    if len(name) > 150:
        suffix = PurePath(name).suffix[:10]
        name = name[:150 - len(suffix)] + suffix
    return name


def _file(part, number):
    content_type = part.get_content_type()
    if part.is_multipart() and part.get_content_maintype() == "multipart":
        data = part.as_bytes(policy=_SOURCE_POLICY)  # The MIME headers name the boundary.
    elif part.is_multipart():  # message/rfc822 and similar containers
        data = b"".join(item.as_bytes(policy=_SOURCE_POLICY) for item in part.get_payload())
    else:
        data = part.get_payload(decode=True) or b""

    if content_type == "text/calendar":
        fallback = "invitation.ics"
    else:
        extension = ".eml" if content_type == "message/rfc822" else mimetypes.guess_extension(content_type)
        fallback = f"attachment-{number}{extension or '.bin'}"
    maintype, _, subtype = content_type.partition("/")
    if maintype in {"message", "multipart"} or not (_MIME_TOKEN.fullmatch(maintype) and _MIME_TOKEN.fullmatch(subtype)):
        maintype, subtype = "application", "octet-stream"
    charset = part.get_content_charset() if maintype == "text" else None
    if charset is not None and not _MIME_TOKEN.fullmatch(charset):
        charset = None
    return _File(_filename(part) or fallback, maintype, subtype, charset, data)


def _parse(raw):
    message = BytesParser(policy=policy.default).parsebytes(raw)
    if message.get_content_type() in _ENCRYPTED:
        raise ForwardError("Encrypted or opaque-signed messages cannot be forwarded")
    plain, html, used = _render(message)
    if html is not None and not (plain or "").strip():
        plain = _visible_text(html)

    referenced = {unquote(value) for value in _CONTENT_ID.findall(unescape(html or ""))}
    related, attachments = [], []
    for part in _leaves(message):
        if any(part is item for item in used) or part.get_content_type() in _REDUNDANT:
            continue
        item = _file(part, len(related) + len(attachments) + 1)
        content_id = header_text(part, "Content-ID").strip("<> ")
        if item.maintype == "image" and content_id in referenced:
            related.append((content_id, item))
        else:
            attachments.append(item)
    original = {name.lower(): header_text(message, name) for name in ("From", "Date", "Subject", "To")}
    return _Source(original, plain or "", html, related, attachments)


def forward_subject(original: str) -> str:
    original = clean_text(original, limit=500)
    if _FORWARD_PREFIX.match(original):
        return original
    return f"Fwd: {original}".rstrip()[:500]


def inspect_source(raw: bytes) -> dict:
    """Describe the original for the preview, including everything that will be sent."""
    source = _parse(raw)
    plain = _normalize_lines(source.plain)
    shown = plain if source.html is None else _normalize_lines(_visible_text(source.html))
    excerpt = {"text": shown[:_MAX_EXCERPT], "truncated": len(shown) > _MAX_EXCERPT}
    if "".join(plain.split()) != "".join(shown.split()):
        # Recipients see one version or the other, depending on their mail client.
        excerpt["plain_version"] = plain[:_MAX_EXCERPT]
        excerpt["truncated"] = excerpt["truncated"] or len(plain) > _MAX_EXCERPT
    files = [(item, {}) for item in source.attachments] + [(item, {"inline": True}) for _, item in source.related]
    return {
        "original": source.original,
        "excerpt": excerpt,
        "attachments": [
            {"filename": item.filename, "content_type": f"{item.maintype}/{item.subtype}",
             "size_bytes": len(item.data), **extra}
            for item, extra in files
        ],
    }


def _insert_intro(html, intro):
    # Comments may contain further <body> tags, for example for Outlook.
    masked = _COMMENT.sub(lambda match: " " * len(match[0]), html)
    body = _BODY_TAG.search(masked)
    position = body.end() if body and not _visible_text(masked[:body.start()]) else 0
    return html[:position] + intro + html[position:]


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
    intro = [section for section in (note.strip("\r\n"), block) if section]
    msg.set_content("\n\n".join([*intro, source.plain]), cte=cte)
    if source.html is not None:
        intro_html = "".join(f"{_as_html(section)}<br>" for section in intro)
        msg.add_alternative(_insert_intro(source.html, intro_html), subtype="html", cte=cte)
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
