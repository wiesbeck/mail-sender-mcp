import re
from email import policy
from email.headerregistry import Address
from email.message import EmailMessage
from email.utils import formatdate, make_msgid
from typing import Literal

from imap_store import append_message
from mcp.types import ToolAnnotations

_DOT_ATOM = r"[A-Za-z0-9!#$%&'*+/=?^_`{|}~-]+(?:\.[A-Za-z0-9!#$%&'*+/=?^_`{|}~-]+)*"
_MESSAGE_ID = re.compile(rf"<{_DOT_ATOM}@(?:{_DOT_ATOM}|\[[!-Z^-~]+\])>")
_REPLY_PREFIX = re.compile(r"^re\s*:", re.IGNORECASE)
_DRAFT_ANNOTATIONS = ToolAnnotations(
    readOnlyHint=False, destructiveHint=False, idempotentHint=False, openWorldHint=True
)


def _new_draft(config, identity, subject, body, body_format):
    identity = identity or config["default_identity"]
    if identity not in config["identities"]:
        raise ValueError("Unknown sender identity")
    sender = config["identities"][identity]
    msg = EmailMessage(policy=policy.SMTP)
    msg["From"] = Address(display_name=sender["name"], addr_spec=sender["email"])
    msg["Subject"] = subject
    msg["Date"] = formatdate(localtime=True)
    msg["Message-ID"] = make_msgid(domain=sender["email"].split("@")[1])
    msg.set_content(body, subtype=body_format, cte="quoted-printable")
    return msg, sender["email"]


def _save_draft(message, sender_address, subject):
    result = append_message("drafts", message.as_bytes())
    result.update(
        {
            "message_id": message["Message-ID"],
            "from": sender_address,
            "subject": subject,
            "sent": False,
        }
    )
    return result


def _has_controls(value, *, allow_tab=False):
    return any(
        (ord(char) < 32 and (not allow_tab or char != "\t")) or ord(char) == 127
        for char in value
    )


def _unfold(value):
    if len(value) > 16000:
        raise ValueError("Original header is too long")
    value = re.sub(r"\r?\n[ \t]+", " ", value).strip(" \t")
    if _has_controls(value, allow_tab=True):
        raise ValueError("Invalid original header")
    return value


def _reply_addresses(values, *, limit):
    if not values or len(values) > limit:
        raise ValueError("Missing or excessive original address headers")
    addresses = {}
    for value in values:
        header = policy.default.header_factory("To", _unfold(value))
        if (
            header.defects
            or not header.addresses
            or any(group.display_name is not None for group in header.groups)
        ):
            raise ValueError("Invalid original addresses")
        for parsed in header.addresses:
            if (
                not parsed.username
                or not parsed.domain
                or _has_controls(parsed.display_name)
            ):
                raise ValueError("Invalid original address")
            addresses.setdefault(parsed.addr_spec, parsed)
    if len(addresses) > limit:
        raise ValueError("Too many original addresses")
    return tuple(addresses.values())


def _thread_headers(original_message_id, references):
    parent = _unfold(original_message_id)
    if len(parent) > 900 or not _MESSAGE_ID.fullmatch(parent):
        raise ValueError("Expected one valid original Message-ID")
    if len(references) > 16:
        raise ValueError("Too many References field values")
    ids = []
    for field in references:
        tokens = _unfold(field).split()
        if not tokens or any(
            len(token) > 900 or not _MESSAGE_ID.fullmatch(token) for token in tokens
        ):
            raise ValueError("Invalid original References")
        ids.extend(tokens)
        if len(ids) > 64:
            raise ValueError("Too many referenced messages")
    # Keep the original chain in order and put the directly replied-to ID last.
    chain = [token for token in dict.fromkeys(ids) if token != parent]
    return parent, " ".join([*chain, parent])


def register_draft_tools(mcp, config):
    @mcp.tool(annotations=_DRAFT_ANNOTATIONS)
    def create_draft(
        subject: str,
        body: str,
        to: list[str] | None = None,
        cc: list[str] | None = None,
        bcc: list[str] | None = None,
        identity: str | None = None,
        body_format: Literal["plain", "html"] = "plain",
    ) -> dict:
        """Create an email draft in the IONOS mailbox. Does not send.

        Drafts can be reviewed and edited in Apple Mail.
        Do not automatically retry if save status is unknown.
        """
        msg, sender = _new_draft(config, identity, subject, body, body_format)
        for header, addresses in (("To", to), ("Cc", cc), ("Bcc", bcc)):
            if addresses:
                validated = tuple(Address(addr_spec=address) for address in addresses)
                if any(not entry.username or not entry.domain for entry in validated):
                    raise ValueError("Invalid address")
                msg[header] = validated
        return _save_draft(msg, sender, subject)

    @mcp.tool(annotations=_DRAFT_ANNOTATIONS)
    def create_reply_draft(
        original_subject: str,
        body: str,
        original_from: list[str],
        original_message_id: str,
        reply_to: list[str] | None = None,
        references: list[str] | None = None,
        identity: str | None = None,
        body_format: Literal["plain", "html"] = "plain",
    ) -> dict:
        """Create a threaded reply in the configured IMAP Drafts folder. Does not send.

        Supply the subject and observed From, Reply-To, Message-ID and References from
        the original message. Ask the user about a surprising Reply-To address before
        saving. This is a reply, not reply-all. The outcome identifies the chosen sender
        and recipients. Review and edit the draft in Apple Mail. Do not retry
        automatically when the append outcome is unknown.
        """
        sender_header = _reply_addresses(original_from, limit=1)
        recipients = (
            _reply_addresses(reply_to, limit=10)
            if reply_to is not None
            else sender_header
        )
        parent, chain = _thread_headers(original_message_id, references or [])
        if len(original_subject) > 998 or _has_controls(original_subject):
            raise ValueError("Invalid original subject")
        subject = original_subject.strip()
        if not _REPLY_PREFIX.match(subject):
            subject = f"Re: {subject}".rstrip()
        msg, sender = _new_draft(config, identity, subject, body, body_format)
        msg["To"] = recipients
        msg["In-Reply-To"] = parent
        msg["References"] = chain
        result = _save_draft(msg, sender, subject)
        result["to"] = [address.addr_spec for address in recipients]
        result["recipient_source"] = "reply-to" if reply_to is not None else "from"
        return result
