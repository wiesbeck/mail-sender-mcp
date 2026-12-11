from typing import Literal

from email import policy
from email.message import EmailMessage
from email.headerregistry import Address
from email.utils import formatdate, make_msgid

from mcp.types import ToolAnnotations
from imap_store import append_message


def register_draft_tools(mcp, config):

    @mcp.tool(
        annotations=ToolAnnotations(
            readOnlyHint=False,
            destructiveHint=False,
            idempotentHint=False,
            openWorldHint=True
        )
    )
    def create_draft(
        subject: str,
        body: str,
        to: list[str] | None = None,
        cc: list[str] | None = None,
        bcc: list[str] | None = None,
        identity: str | None = None,
        body_format: Literal["plain", "html"] = "plain"
    ) -> dict:
        """Create an email draft in the IONOS mailbox.

        Does not send any email.
        Drafts can be reviewed and edited in Apple Mail.
        Do not automatically retry if save status
        is unknown.
        """

        identity = identity or config["default_identity"]

        if identity not in config["identities"]:
            raise ValueError("Unknown sender identity")

        sender = config["identities"][identity]

        msg = EmailMessage(policy=policy.SMTP)

        msg["From"] = Address(
            display_name=sender["name"],
            addr_spec=sender["email"]
        )

        for header, addresses in [
            ("To", to),
            ("Cc", cc),
            ("Bcc", bcc)
        ]:
            if addresses:
                validated = []

                for address in addresses:
                    parsed = Address(addr_spec=address)

                    if not parsed.username or not parsed.domain:
                        raise ValueError("Invalid address")

                    validated.append(parsed)

                msg[header] = tuple(validated)

        msg["Subject"] = subject
        msg["Date"] = formatdate(localtime=True)
        msg["Message-ID"] = make_msgid(
            domain=sender["email"].split("@")[1]
        )

        msg.set_content(
            body,
            subtype=body_format,
            cte="quoted-printable"
        )

        result = append_message(
            "drafts",
            msg.as_bytes()
        )

        result.update({
            "message_id": msg["Message-ID"],
            "from": sender["email"],
            "subject": subject,
            "sent": False
        })

        return result
