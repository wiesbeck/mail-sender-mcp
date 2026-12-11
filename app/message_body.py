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
