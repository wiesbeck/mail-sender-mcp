import re
from html import escape

_HTML_BODY_END = re.compile(r"</body\s*>", re.IGNORECASE)


def render_body(body: str, body_format: str, signature: str | None) -> str:
    """Append the configured plain-text signature to a draft or prepared body."""
    if not signature:
        return body
    if body_format == "plain":
        return body.rstrip("\r\n") + "\n\n-- \n" + signature

    signature_html = "<br>".join(escape(line) for line in signature.splitlines())
    block = "<div>-- <br>" + signature_html + "</div>"
    closing_body = _HTML_BODY_END.search(body)
    if closing_body:
        return body[:closing_body.start()] + block + body[closing_body.start():]
    return body + block


def clean_text(value: str, *, limit: int) -> str:
    """Make a value from an untrusted message safe for JSON and single-line headers."""
    value = re.sub("[\ud800-\udc7f\udd00-\udfff]", "\ufffd", value)
    value = value.encode("utf-8", "surrogateescape").decode("utf-8", "replace")
    value = "".join(char if char.isprintable() else " " for char in value)
    return " ".join(value.split())[:limit]


def header_text(message, name: str, *, limit: int = 500) -> str:
    """Decode the first matching header, tolerating malformed values."""
    try:
        value = str(message.get(name) or "")
    except Exception:  # The email package raises varied errors for malformed headers.
        value = next((str(raw) for key, raw in message.raw_items() if key.lower() == name.lower()), "")
    return clean_text(value, limit=limit)
