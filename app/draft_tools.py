import base64
import binascii
import hashlib
import json
import re
from email import policy
from email.headerregistry import Address
from email.message import EmailMessage
from email.utils import formatdate, make_msgid
from typing import Literal
from uuid import UUID

from imap_store import append_message, find_draft
from mcp.types import ToolAnnotations
from message_body import render_body
from pydantic import BaseModel
from reply_draft_state import ReplyDraftState

_DOT_ATOM = r"[A-Za-z0-9!#$%&'*+/=?^_`{|}~-]+(?:\.[A-Za-z0-9!#$%&'*+/=?^_`{|}~-]+)*"
_MESSAGE_ID = re.compile(rf"<{_DOT_ATOM}@(?:{_DOT_ATOM}|\[[!-Z^-~]+\])>")
_REPLY_PREFIX = re.compile(r"^re\s*:", re.IGNORECASE)
_MIME_TOKEN = r"[A-Za-z0-9!#$%&'*+.^_`|~-]{1,127}"
_MIME_TYPE = re.compile(rf"{_MIME_TOKEN}/{_MIME_TOKEN}")
_MAX_ATTACHMENTS = 5
_MAX_ATTACHMENT_BYTES = 5 * 1024 * 1024
_DRAFT_ANNOTATIONS = ToolAnnotations(
    readOnlyHint=False, destructiveHint=False, idempotentHint=False, openWorldHint=True
)


class ReplyAttachment(BaseModel):
    filename: str
    base64_data: str
    content_type: str = "application/octet-stream"


def _new_draft(config, identity, subject, body, body_format):
    identity = identity or config["default_identity"]
    if identity not in config["identities"]:
        raise ValueError("Unknown sender identity")
    sender = config["identities"][identity]
    msg = EmailMessage(policy=policy.SMTP)
    sender_address = Address(display_name=sender["name"], addr_spec=sender["email"])
    msg["From"] = sender_address
    msg["Subject"] = subject
    msg["Date"] = formatdate(localtime=True)
    msg["Message-ID"] = make_msgid(domain=sender_address.domain)
    body = render_body(body, body_format, sender.get("signature"))
    msg.set_content(body, subtype=body_format, cte="quoted-printable")
    return msg, sender["email"], body


def _save_draft(message, sender_address, subject, append):
    result = append("drafts", message.as_bytes())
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


def _reply_addresses(values, *, limit, allow_groups=False):
    if not values or len(values) > limit:
        raise ValueError("Missing or excessive original address headers")
    addresses = {}
    for value in values:
        header = policy.default.header_factory("To", _unfold(value))
        has_named_group = any(group.display_name is not None for group in header.groups)
        if (
            header.defects
            or (has_named_group and not allow_groups)
            or (not header.addresses and not has_named_group)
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


def _reply_target(original_from, reply_to):
    original_sender = _reply_addresses(original_from, limit=1)
    if reply_to is None:
        return original_sender
    return _reply_addresses(reply_to, limit=10)


def _take_new_addresses(addresses, seen):
    recipients = []
    for address in addresses:
        key = address.addr_spec.lower()
        if key not in seen:
            seen.add(key)
            recipients.append(address)
    return tuple(recipients)


def _reply_all_recipients(config, primary, original_to, original_cc):
    seen = {sender["email"].lower() for sender in config["identities"].values()}
    original_to = _reply_addresses(original_to, limit=100, allow_groups=True) if original_to else ()
    original_cc = _reply_addresses(original_cc, limit=100, allow_groups=True) if original_cc else ()
    to = _take_new_addresses((*primary, *original_to), seen)
    cc = _take_new_addresses(original_cc, seen)
    if not to and not cc:
        raise ValueError("No reply-all recipients remain after excluding configured senders")
    return to, cc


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


def _add_reply_attachments(msg, attachments):
    if len(attachments) > _MAX_ATTACHMENTS:
        raise ValueError(f"At most {_MAX_ATTACHMENTS} attachments are allowed")

    remaining = _MAX_ATTACHMENT_BYTES
    metadata = []
    fingerprints = []
    for attachment in attachments:
        filename = attachment.filename
        if (
            filename.strip() in {"", ".", ".."}
            or not filename.isprintable()
            or "/" in filename
            or "\\" in filename
            or len(filename.encode("utf-8")) > 255
        ):
            raise ValueError("Attachment filename must be a plain basename")
        if not _MIME_TYPE.fullmatch(attachment.content_type):
            raise ValueError("Invalid attachment content type")

        content_type = attachment.content_type.lower()
        maintype, subtype = content_type.split("/")
        if maintype in {"message", "multipart"}:
            # Keep complete MIME messages and containers as opaque file bytes.
            maintype, subtype = "application", "octet-stream"
            content_type = "application/octet-stream"

        if len(attachment.base64_data) > 4 * ((remaining + 2) // 3):
            raise ValueError("Attachments exceed 5 MiB in total")
        try:
            data = base64.b64decode(attachment.base64_data, validate=True)
        except (binascii.Error, ValueError):
            raise ValueError("Invalid attachment Base64 data") from None
        remaining -= len(data)
        if remaining < 0:
            raise ValueError("Attachments exceed 5 MiB in total")

        msg.add_attachment(data, maintype=maintype, subtype=subtype, filename=filename)
        metadata.append({
            "filename": filename,
            "content_type": content_type,
            "size_bytes": len(data),
        })
        fingerprints.append((filename, content_type, hashlib.sha256(data).hexdigest()))

    return metadata, fingerprints


def register_draft_tools(mcp, config, *, save_draft_bytes=None, lookup_draft=None):
    state = ReplyDraftState()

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
        """Create an email draft in the configured IMAP Drafts folder. Does not send.

        Drafts can be reviewed and edited in the user's mail client.
        Do not automatically retry if save status is unknown.
        """
        msg, sender, _ = _new_draft(config, identity, subject, body, body_format)
        for header, addresses in (("To", to), ("Cc", cc), ("Bcc", bcc)):
            if addresses:
                validated = tuple(Address(addr_spec=address) for address in addresses)
                if any(not entry.username or not entry.domain for entry in validated):
                    raise ValueError("Invalid address")
                msg[header] = validated
        return _save_draft(msg, sender, subject, save_draft_bytes or append_message)

    @mcp.tool(
        annotations=ToolAnnotations(readOnlyHint=True, idempotentHint=True, openWorldHint=False)
    )
    def suggest_reply_identity(
        original_to: list[str] | None = None,
        original_cc: list[str] | None = None,
    ) -> dict:
        """Suggest a configured sender identity from the observed original To and Cc.

        Only exact configured address matches count, ignoring capitalization.
        If there is no match or more than one candidate, there is no recommendation.
        Ask the user to choose if ambiguous. Do not infer a hidden recipient or
        switch to a private sender for an unmatched dedicated address.
        Pass the chosen identity explicitly to create_reply_draft. This tool
        does not create, change or send a draft.
        """
        recipients = set()
        for values in (original_to, original_cc):
            if values:
                recipients.update(
                    address.addr_spec.lower()
                    for address in _reply_addresses(values, limit=100, allow_groups=True)
                )
        candidates = [
            {"identity": identity, "email": sender["email"]}
            for identity, sender in sorted(config["identities"].items())
            if sender["email"].lower() in recipients
        ]
        if len(candidates) == 1:
            return {
                "status": "suggested",
                "identity": candidates[0]["identity"],
                "candidates": candidates,
            }
        return {
            "status": "ambiguous" if candidates else "no_match",
            "identity": None,
            "candidates": candidates,
        }

    @mcp.tool(
        annotations=ToolAnnotations(readOnlyHint=True, idempotentHint=True, openWorldHint=False)
    )
    def preview_reply_all(
        original_from: list[str],
        original_to: list[str] | None = None,
        original_cc: list[str] | None = None,
        reply_to: list[str] | None = None,
    ) -> dict:
        """Preview reply-all without creating a draft.

        Use only observed original From, Reply-To, To and Cc headers. The
        primary reply address and original To go to An (to); original Cc
        goes to CC (cc). Configured sender identities and duplicates are
        excluded. Hidden recipients are never included. Show both lists
        separately to the user before saving a reply-all draft.
        """
        primary = _reply_target(original_from, reply_to)
        to, cc = _reply_all_recipients(config, primary, original_to, original_cc)
        return {
            "to": [address.addr_spec for address in to],
            "cc": [address.addr_spec for address in cc],
            "recipient_source": "reply-to" if reply_to is not None else "from",
        }

    @mcp.tool(
        annotations=ToolAnnotations(
            readOnlyHint=False, destructiveHint=False, idempotentHint=True, openWorldHint=True
        )
    )
    def create_reply_draft(
        request_id: UUID,
        original_subject: str,
        body: str,
        original_from: list[str],
        original_message_id: str,
        reply_to: list[str] | None = None,
        references: list[str] | None = None,
        identity: str | None = None,
        body_format: Literal["plain", "html"] = "plain",
        attachments: list[ReplyAttachment] | None = None,
        reply_all: bool = False,
        original_to: list[str] | None = None,
        original_cc: list[str] | None = None,
    ) -> dict:
        """Create a threaded reply in the configured IMAP Drafts folder. Does not send.

        Supply the subject and observed From, Reply-To, Message-ID and References from
        the original message. Use suggest_reply_identity with the original To and Cc
        to check for a matching sender before saving a reply to a dedicated address.
        Pass the chosen identity explicitly. Ask the user about a surprising Reply-To
        address before saving. For reply_all, call preview_reply_all and show
        An and CC separately before saving. Pass the same observed headers.
        The result and the stored status include separate to and cc lists for
        reply-all. Use one UUID per intended reply and reuse it for the same
        request. If the save is uncertain, call get_reply_draft_status with that
        UUID. Review and edit the draft in the mail client. Supply up to five explicit
        Base64 attachments, at most 5 MiB decoded in total, with filenames and
        optional MIME types. Only the supplied files are attached.
        """
        request_id = str(UUID(str(request_id)))
        recipients = _reply_target(original_from, reply_to)
        cc = ()
        if reply_all:
            recipients, cc = _reply_all_recipients(config, recipients, original_to, original_cc)
        parent, chain = _thread_headers(original_message_id, references or [])
        if len(original_subject) > 998 or _has_controls(original_subject):
            raise ValueError("Invalid original subject")
        subject = original_subject.strip()
        if not _REPLY_PREFIX.match(subject):
            subject = f"Re: {subject}".rstrip()
        msg, sender, body = _new_draft(config, identity, subject, body, body_format)
        if recipients:
            msg["To"] = recipients
        if cc:
            msg["Cc"] = cc
        msg["In-Reply-To"] = parent
        msg["References"] = chain
        recipient_source = "reply-to" if reply_to is not None else "from"
        fingerprint_fields = [
            str(msg["From"]), str(msg["To"]), subject, parent, chain,
            body, body_format, recipient_source,
        ]
        attachment_metadata, attachment_fingerprints = _add_reply_attachments(
            msg, attachments or []
        )
        if attachment_fingerprints:
            fingerprint_fields.append(attachment_fingerprints)
        if reply_all:
            fingerprint_fields.append(["reply_all", str(msg["Cc"]) if cc else None])
        fingerprint = hashlib.sha256(json.dumps(fingerprint_fields).encode("utf-8")).hexdigest()
        payload = msg.as_bytes()
        initial = {
            "request_id": request_id,
            "status": "save_unknown",
            "message_id": str(msg["Message-ID"]),
            "from": sender,
            "to": [address.addr_spec for address in recipients],
            "subject": subject,
            "recipient_source": recipient_source,
            "folder_type": "drafts",
            "sent": False,
        }
        if attachment_metadata:
            initial["attachments"] = attachment_metadata
        if reply_all:
            initial["cc"] = [address.addr_spec for address in cc]
            initial["reply_all"] = True
        existing = state.reserve(request_id, fingerprint, initial)
        if existing is not None:
            return existing
        result = (save_draft_bytes or append_message)("drafts", payload)
        return state.finish(request_id, {**initial, **result})

    @mcp.tool(
        annotations=ToolAnnotations(readOnlyHint=True, idempotentHint=True, openWorldHint=True)
    )
    def get_reply_draft_status(request_id: UUID) -> dict:
        """Read the recorded reply draft outcome. Does not create or send email.

        If APPEND is still pending or was interrupted, look for the exact
        Message-ID in Drafts. A missing match leaves the outcome uncertain.
        """
        request_id = str(UUID(str(request_id)))
        outcome = state.get(request_id)
        if outcome is None:
            return {"request_id": request_id, "status": "not_found", "sent": False}
        if outcome["status"] != "save_unknown":
            return outcome
        found = (lookup_draft or find_draft)(outcome["message_id"])
        if found is None:
            return state.get(request_id)
        confirmed = {**outcome, **found}
        confirmed.pop("error", None)
        return state.finish(request_id, confirmed)
