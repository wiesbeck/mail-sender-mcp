from typing import Literal

from mcp.types import ToolAnnotations

from gate import dispatch, get_status, prepare
from mailer import check_smtp, send_message


def register_mail_tools(mcp, config):
    @mcp.tool(
        annotations=ToolAnnotations(
            readOnlyHint=True, destructiveHint=False, idempotentHint=True, openWorldHint=True
        )
    )
    def check_status() -> dict:
        """Check TLS and authenticate to SMTP without sending mail."""
        try:
            return check_smtp(config)
        except Exception as exc:
            return {"status": "error", "authenticated": False, "error": type(exc).__name__}

    @mcp.tool(
        annotations=ToolAnnotations(
            readOnlyHint=False, destructiveHint=False, idempotentHint=True, openWorldHint=False
        )
    )
    def prepare_email(
        request_id: str,
        to: list[str],
        subject: str,
        body: str,
        cc: list[str] | None = None,
        bcc: list[str] | None = None,
        identity: str | None = None,
        body_format: Literal["plain", "html"] = "plain",
    ) -> dict:
        """Prepare an immutable email with any configured text and S/MIME signatures. Does not send.

        Use a separate UUID for each intended message. Present the exact preview
        and obtain explicit user approval before calling send_email. For
        awaiting_approval, ask the operator to approve the stored preview in the
        web console or local CLI. The status rejected is final. Never create a replacement ID to retry uncertain delivery.
        """
        return prepare(config, request_id, to, subject, body, cc, bcc, identity, body_format)

    @mcp.tool(
        annotations=ToolAnnotations(
            readOnlyHint=False, destructiveHint=True, idempotentHint=True, openWorldHint=True
        )
    )
    def send_email(request_id: str) -> dict:
        """Send an approved, immutable prepared message, signing with S/MIME when configured.

        Require explicit approval of the preview and any independent operator
        approval the server requests. A forward from prepare_forward with status
        ready needs no further confirmation when the user already asked for it.
        Check get_send_status for uncertain outcomes. After not_sent, nothing was
        submitted and a new UUID is safe. Otherwise do not retry with a new UUID.
        """
        return dispatch(config, request_id, lambda **payload: send_message(config=config, **payload))

    @mcp.tool(
        annotations=ToolAnnotations(readOnlyHint=True, idempotentHint=True, openWorldHint=False)
    )
    def get_send_status(request_id: str) -> dict:
        """Read the status of a prepared or sent message without sending anything."""
        return get_status(config, request_id)
