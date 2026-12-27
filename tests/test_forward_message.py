from email import policy
from email.message import EmailMessage
from email.parser import BytesParser

import time

import pytest

from forward_message import ForwardError, fill_message, forward_subject, inspect_source
from message_body import header_text

HEADERS = (
    "From: Adler <info@adler.example.invalid>\r\n"
    "To: sender@example.invalid\r\n"
    "Subject: Reservierung <3. Januar>\r\n"
    "Date: Sun, 27 Dec 2026 19:42:00 +0100\r\n"
    "MIME-Version: 1.0\r\n"
)
BLOCK = (
    "---------- Weitergeleitete Nachricht ----------\n"
    "Von: Adler <info@adler.example.invalid>\n"
    "Datum: Sun, 27 Dec 2026 19:42:00 +0100\n"
    "Betreff: Reservierung <3. Januar>\n"
    "An: sender@example.invalid\n"
)
NOTE = "Unser Tisch <Samstag>\n\n-- \nJordan"


def raw(content_type, body, encoding="8bit"):
    if isinstance(body, str):
        body = body.encode()
    return f"{HEADERS}Content-Type: {content_type}\r\nContent-Transfer-Encoding: {encoding}\r\n\r\n".encode() + body


def multipart(subtype, *parts, parameters=""):
    body = b"".join(b"--b\r\n" + part + b"\r\n" for part in parts) + b"--b--\r\n"
    return f'{HEADERS}Content-Type: multipart/{subtype}; boundary="b"{parameters}\r\n\r\n'.encode() + body


def part(headers, body):
    return headers.encode() + b"\r\n\r\n" + (body if isinstance(body, bytes) else body.encode())


def source(plain=None, html=None):
    msg = EmailMessage(policy=policy.SMTP)
    msg["From"] = "Adler <info@adler.example.invalid>"
    msg["To"] = "sender@example.invalid"
    msg["Subject"] = "Reservierung <3. Januar>"
    msg["Date"] = "Sun, 27 Dec 2026 19:42:00 +0100"
    if plain is not None:
        msg.set_content(plain)
    if html is not None:
        (msg.add_alternative if plain is not None else msg.set_content)(html, subtype="html")
    return msg


def forward(original, note=NOTE, cte="quoted-printable"):
    msg = EmailMessage(policy=policy.SMTP)
    msg["From"] = "sender@example.invalid"
    msg["Subject"] = "Fwd: x"
    fill_message(msg, original, note, cte=cte)
    result = BytesParser(policy=policy.default).parsebytes(msg.as_bytes())
    assert result["From"] == "sender@example.invalid" and result["Subject"] == "Fwd: x"
    return result


def text(message, kind="plain"):
    body = message.get_body((kind,))
    return None if body is None else body.get_content().replace("\r\n", "\n")


def attachments(message):
    return [
        (item.get_filename(), item.get_content_type(), item.get_payload(decode=True))
        for item in message.walk() if item.get_content_disposition() == "attachment"
    ]


@pytest.mark.parametrize("original, expected", [
    ("Tisch", "Fwd: Tisch"), ("Fwd: x", "Fwd: x"), ("FW: x", "FW: x"), ("wg: x", "wg: x"),
    ("", "Fwd:"), ("a\r\nBcc: x", "Fwd: a Bcc: x"), ("ü" * 600, "Fwd: " + "ü" * 495),
])
def test_subject_prefix(original, expected):
    assert forward_subject(original) == expected


def test_plain_message():
    result = forward(source("Tisch für zwei").as_bytes())
    assert text(result) == f"{NOTE}\n\n{BLOCK}\nTisch für zwei\n"
    assert text(result, "html") is None


def test_empty_note_starts_with_header_block():
    assert text(forward(source("Tisch").as_bytes(), note="")).startswith(BLOCK)


def test_html_and_plain_versions():
    html = '<html><head><title>T</title></head><body class="x"><p>Tisch</p></body></html>'
    result = forward(source("Nur Text", html).as_bytes())
    assert NOTE in text(result) and BLOCK in text(result) and "Nur Text" in text(result)
    page = text(result, "html")
    before, after = page.split("<p>Tisch</p>")
    assert before.startswith('<html><head><title>T</title></head><body class="x">')
    assert "Unser Tisch &lt;Samstag&gt;" in before
    assert "Betreff: Reservierung &lt;3. Januar&gt;" in before
    assert "Weitergeleitete Nachricht" not in after


def test_html_only_excerpt():
    html = "<style>p{color:red}</style><script>evil()</script><p>Tisch f&uuml;r zwei</p><p>19 Uhr</p>"
    original = source(html=html).as_bytes()
    excerpt = inspect_source(original)["excerpt"]["text"]
    assert excerpt.split() == ["Tisch", "für", "zwei", "19", "Uhr"]
    assert "\n" in excerpt
    result = forward(original)
    assert "Tisch für zwei" in text(result)
    assert html in text(result, "html")


def test_source_details():
    details = inspect_source(source("Tisch").as_bytes())
    assert details == {
        "original": {
            "from": "Adler <info@adler.example.invalid>",
            "date": "Sun, 27 Dec 2026 19:42:00 +0100",
            "subject": "Reservierung <3. Januar>",
            "to": "sender@example.invalid",
        },
        "excerpt": {"text": "Tisch", "truncated": False},
        "attachments": [],
    }


def test_pdf_is_unchanged():
    data = b"%PDF-1.7\r\n\x00\xff\n"
    msg = source("Tisch", "<p>Tisch</p>")
    msg.add_attachment(data, maintype="application", subtype="pdf", filename="Bestätigung.pdf")
    assert attachments(forward(msg.as_bytes())) == [("Bestätigung.pdf", "application/pdf", data)]
    assert inspect_source(msg.as_bytes())["attachments"] == [
        {"filename": "Bestätigung.pdf", "content_type": "application/pdf", "size_bytes": len(data)}
    ]


def test_inline_image_keeps_content_id():
    msg = source("Tisch", '<img src="cid:logo@x">')
    msg.get_body(("html",)).add_related(b"png-bytes", "image", "png", cid="<logo@x>")
    msg.add_attachment(b"other", maintype="image", subtype="png", filename="foto.png")
    result = forward(msg.as_bytes())
    images = [item for item in result.walk() if item["Content-ID"] == "<logo@x>"]
    assert [item.get_payload(decode=True) for item in images] == [b"png-bytes"]
    assert images[0].get_content_disposition() == "inline"
    assert [item[0] for item in attachments(result)] == ["foto.png"]
    listed = inspect_source(msg.as_bytes())["attachments"]
    assert [(item["filename"], item.get("inline", False)) for item in listed] == [("foto.png", False), ("attachment-1.png", True)]


def test_calendar_becomes_file():
    calendar = "BEGIN:VCALENDAR\r\nMETHOD:REQUEST\r\nSUMMARY:Grüße\r\nEND:VCALENDAR"
    original = multipart(
        "alternative",
        part("Content-Type: text/plain", "Tisch"),
        part('Content-Type: text/calendar; charset="utf-8"; method=REQUEST\r\nContent-Transfer-Encoding: 8bit', calendar),
    )
    result = forward(original)
    assert attachments(result) == [("invitation.ics", "text/calendar", calendar.encode())]
    item = next(item for item in result.walk() if item.get_content_type() == "text/calendar")
    assert item.get_param("method") is None


def test_attached_message_is_opaque():
    msg = source("Tisch")
    msg.add_attachment(source("Innen"))
    name, content_type, data = attachments(forward(msg.as_bytes()))[0]
    assert (name, content_type) == ("attachment-1.eml", "application/octet-stream")
    assert b"Innen" in data and data.startswith(b"From: Adler")


def test_filename_fallbacks():
    original = multipart(
        "mixed",
        part("Content-Type: text/plain", "Tisch"),
        part("Content-Type: application/pdf", b"one"),
        part('Content-Type: application/pdf\r\nContent-Disposition: attachment; filename="../a\\\\b.pdf"', b"two"),
        part("Content-Type: application/pdf\r\nContent-Disposition: attachment; filename*=utf-8''x%0D%0Ay%2Fz.pdf", b"three"),
    )
    names = [item[0] for item in attachments(forward(original))]
    assert names[0] == "attachment-1.pdf"
    assert len(names) == 3 and all(name.endswith(".pdf") for name in names)
    assert not any(char in name for name in names for char in "/\\\r\n")


@pytest.mark.parametrize("charset", ["x-unknown", "utf-8", "us-ascii"])
def test_bad_charset_is_replaced(charset):
    original = raw(f"text/plain; charset={charset}", b"Tisch f\xfcr zwei")
    assert "Tisch f" in inspect_source(original)["excerpt"]["text"]
    assert "r zwei" in text(forward(original))


def test_signed_source_uses_inner_content():
    original = multipart(
        "signed",
        part("Content-Type: text/plain", "Tisch"),
        part("Content-Type: application/pkcs7-signature; name=smime.p7s", b"signature"),
        parameters='; protocol="application/pkcs7-signature"',
    )
    result = forward(original)
    assert "Tisch" in text(result) and attachments(result) == []


@pytest.mark.parametrize("original", [
    raw("application/pkcs7-mime; smime-type=enveloped-data", b"x"),
    multipart("encrypted", part("Content-Type: application/pgp-encrypted", "Version: 1")),
])
def test_encrypted_source_is_rejected(original):
    with pytest.raises(ForwardError, match="Encrypted"):
        inspect_source(original)
    with pytest.raises(ForwardError, match="Encrypted"):
        forward(original)


def test_excerpt_limit():
    excerpt = inspect_source(source("x" * 5000).as_bytes())["excerpt"]
    assert len(excerpt["text"]) == 2000 and excerpt["truncated"] is True


def test_message_with_attachment_only():
    original = raw("application/pdf; name=karte.pdf", b"pdf")
    result = forward(original)
    assert BLOCK in text(result)
    assert attachments(result) == [("karte.pdf", "application/pdf", b"pdf")]
    assert inspect_source(original)["excerpt"]["text"] == ""


def test_transfer_encoding_applies_to_text():
    result = forward(source("Tisch", "<p>Tisch</p>").as_bytes(), cte="base64")
    encodings = {item["Content-Transfer-Encoding"] for item in result.walk() if item.get_content_maintype() == "text"}
    assert encodings == {"base64"}


def test_all_inline_text_parts_stay_visible():
    original = multipart(
        "mixed",
        part("Content-Type: text/plain", "Tisch"),
        part("Content-Type: application/pdf; name=karte.pdf", b"pdf"),
        part("Content-Type: text/html", "<p>Fusszeile</p>"),
    )
    result = forward(original, note="Notiz")
    for kind in ("plain", "html"):
        content = text(result, kind)
        assert content.index("Weitergeleitete Nachricht") < content.index("Tisch") < content.index("Fusszeile")
    assert [item[0] for item in attachments(result)] == ["karte.pdf"]


def test_header_block_is_visible_with_conditional_body_tags():
    html = '<!--[if mso]><body class="mso"><![endif]--><!--[if !mso]><!--><body class="full"><!--<![endif]--><p>Tisch</p>'
    page = text(forward(source(html=html).as_bytes()), "html")
    assert page.index('<body class="full">') < page.index("Weitergeleitete Nachricht")


def test_amp_version_is_dropped():
    original = multipart(
        "alternative",
        part("Content-Type: text/plain", "Tisch"),
        part("Content-Type: text/x-amp-html", "<html amp4email></html>"),
    )
    assert attachments(forward(original)) == []


def test_banner_does_not_replace_the_actual_mail():
    original = multipart(
        "mixed",
        part("Content-Type: text/plain", "[EXTERNAL]"),
        part('Content-Type: multipart/alternative; boundary="i"',
             "--i\r\nContent-Type: text/plain\r\n\r\nTisch\r\n--i\r\nContent-Type: text/html\r\n\r\n"
             "<html><body><p>Tisch</p></body></html>\r\n--i--"),
    )
    result = forward(original, note="Notiz")
    assert attachments(result) == []
    for kind in ("plain", "html"):
        content = text(result, kind)
        assert content.index("Weitergeleitete Nachricht") < content.index("[EXTERNAL]") < content.index("Tisch")
        assert content.count("Tisch") == 1


def test_named_text_file_stays_an_attachment():
    original = multipart(
        "mixed", part("Content-Type: text/plain", "Tisch"), part("Content-Type: text/plain; name=log.txt", "Log"),
    )
    assert attachments(forward(original)) == [("log.txt", "text/plain", b"Log")]


def test_related_start_parameter_selects_the_body():
    original = multipart(
        "related",
        part("Content-Type: image/png\r\nContent-ID: <logo>", b"png"),
        part("Content-Type: text/html\r\nContent-ID: <root>", '<p>Tisch</p><img src="cid:logo">'),
        parameters='; start="<root>"',
    )
    result = forward(original)
    assert "<p>Tisch</p>" in text(result, "html") and attachments(result) == []


def test_preview_shows_html_and_a_different_plain_version():
    excerpt = inspect_source(source("Bitte HTML nutzen", "<p>Login code 4711</p>").as_bytes())["excerpt"]
    assert excerpt == {"text": "Login code 4711", "truncated": False, "plain_version": "Bitte HTML nutzen"}
    same = inspect_source(source("Tisch\n\n19 Uhr", "<p>Tisch</p><p>19 Uhr</p>").as_bytes())["excerpt"]
    assert "plain_version" not in same


def test_excerpt_cannot_push_text_out_of_view_with_blank_lines():
    excerpt = inspect_source(source("Hi" + "\n" * 3000 + "geheim").as_bytes())["excerpt"]
    assert excerpt == {"text": "Hi\n\ngeheim", "truncated": False}


def test_only_exactly_referenced_images_are_inline():
    original = multipart(
        "mixed",
        part("Content-Type: text/html", '<a href="cid:doc12">x</a><a href="cid:file">y</a>'),
        part("Content-Type: application/pdf; name=a.pdf\r\nContent-ID: <doc1>", b"one"),
        part("Content-Type: application/pdf; name=b.pdf\r\nContent-ID: <file>", b"two"),
    )
    assert [item[0] for item in attachments(forward(original))] == ["a.pdf", "b.pdf"]
    assert all("inline" not in item for item in inspect_source(original)["attachments"])


@pytest.mark.parametrize("charset, data, expected", [
    ("utf-8", "Grüße ".encode() + b"\xff", "Grüße \ufffd"),
    ("iso-8859-1", "50 € – ok".encode("cp1252"), "50 € – ok"),
    ("us-ascii", "Grüße".encode(), "Grüße"),
    ("x-unknown", "Grüße".encode("cp1252"), "Grüße"),
])
def test_only_unreadable_characters_are_replaced(charset, data, expected):
    assert inspect_source(raw(f"text/plain; charset={charset}", data))["excerpt"]["text"] == expected


def test_signature_file_outside_signed_mail_is_kept():
    original = multipart(
        "mixed",
        part("Content-Type: text/plain", "Tisch"),
        part("Content-Type: application/pkcs7-signature; name=vertrag.pdf.p7s", b"sig"),
    )
    assert [item[0] for item in attachments(forward(original))] == ["vertrag.pdf.p7s"]


def test_header_block_is_not_placed_in_a_comment():
    html = "<html><!-- <body> --><body><p>Tisch</p><!-- <body> --></body></html>"
    page = text(forward(source(html=html).as_bytes()), "html")
    assert "<!-- <body> --><body><div>" in page


@pytest.mark.parametrize("html", ["<body" * 60000, "<!--" * 75000, "<a " * 100000])
def test_malformed_html_does_not_stall(html):
    original = source(html=html).as_bytes()
    started = time.monotonic()
    inspect_source(original)
    forward(original)
    assert time.monotonic() - started < 2


@pytest.mark.parametrize("value", ["a," * 50000, '"' * 100000])
def test_oversized_header_does_not_stall(value):
    started = time.monotonic()
    message = BytesParser(policy=policy.default).parsebytes(f"From: {value}\r\n\r\n".encode())
    assert len(header_text(message, "From")) == 500
    assert time.monotonic() - started < 1


def test_attached_multipart_container_stays_a_file():
    inner = b"--i\r\nContent-Type: text/plain\r\n\r\nInnen\r\n--i--"
    original = multipart(
        "mixed",
        part("Content-Type: text/plain", "Tisch"),
        part('Content-Type: multipart/alternative; boundary="i"\r\n'
             'Content-Disposition: attachment; filename="document.mime"', inner),
    )
    result = forward(original)
    name, content_type, data = attachments(result)[0]
    assert (name, content_type) == ("document.mime", "application/octet-stream")
    assert b'boundary="i"' in data and inner in data
    assert "Innen" not in text(result)
    assert [item["filename"] for item in inspect_source(original)["attachments"]] == ["document.mime"]
