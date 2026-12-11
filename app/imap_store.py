import imaplib
import json
import ssl
import time

from pathlib import Path


def append_message(folder_type, message_bytes):

    config = json.loads(
        Path("/config/imap.json").read_text()
    )

    folder = config["folders"][folder_type]

    flags = {
        "drafts": r"(\Draft \Seen)",
        "sent": r"(\Seen)"
    }[folder_type]

    password = Path(
        config["password_file"]
    ).read_text()

    imap = None
    appending = False

    result = {
        "folder": folder,
        "folder_type": folder_type,
        "status": "not_saved"
    }

    try:
        imap = imaplib.IMAP4_SSL(
            config["host"],
            config["port"],
            ssl_context=ssl.create_default_context(),
            timeout=config["timeout"]
        )

        imap.login(config["username"], password)

        appending = True

        status, response = imap.append(
            f'"{folder}"',
            flags,
            time.time(),
            message_bytes
        )

        if status != "OK":
            result["status"] = "rejected"
            return result

        result["status"] = "saved"

        _, uid_data = imap.response("APPENDUID")

        if uid_data and uid_data[0]:
            uid_parts = uid_data[0].decode().split()

            if len(uid_parts) == 2:
                result["uid_validity"] = uid_parts[0]
                result["uid"] = uid_parts[1]

    except Exception as exc:
        if result["status"] != "saved":
            result["status"] = (
                "save_unknown" if appending
                else "not_saved"
            )

        result["error"] = type(exc).__name__

    finally:
        if imap is not None:
            try:
                imap.logout()
            except Exception:
                pass

    return result
