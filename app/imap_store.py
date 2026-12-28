import imaplib
import ssl
import time
from email import policy
from email.parser import BytesParser
from pathlib import Path


def _password(config):
    return Path(config["password_file"]).read_text().rstrip("\r\n")


def append_message(folder_type, message_bytes, *, config):
    password = _password(config)

    folder = config["folders"][folder_type]

    flags = {
        "drafts": r"(\Draft \Seen)",
        "sent": r"(\Seen)"
    }[folder_type]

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
            _quoted(folder),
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


def _quoted(value):
    return '"' + value.replace("\\", "\\\\").replace('"', '\\"') + '"'


def find_draft(message_id: str, *, config) -> dict | None:
    """Find one exact Message-ID match in the configured Drafts folder."""
    if (
        not isinstance(message_id, str)
        or not message_id
        or len(message_id) > 998
        or any(ord(char) < 32 or ord(char) == 127 for char in message_id)
    ):
        return None

    imap = None
    try:
        password = _password(config)
        folder = config["folders"]["drafts"]
        imap = imaplib.IMAP4_SSL(
            config["host"],
            config["port"],
            ssl_context=ssl.create_default_context(),
            timeout=config["timeout"],
        )
        imap.login(config["username"], password)

        status, _ = imap.select(_quoted(folder), readonly=True)
        if status != "OK":
            return None

        status, data = imap.uid(
            "SEARCH", None, "HEADER", "Message-ID", _quoted(message_id)
        )
        if status != "OK" or not data or not data[0]:
            return None

        candidates = data[0].split()
        if len(candidates) > 16 or any(not uid.isdigit() for uid in candidates):
            return None

        exact = []
        for uid in candidates:
            status, fetched = imap.uid(
                "FETCH", uid, "(BODY.PEEK[HEADER.FIELDS (MESSAGE-ID)])"
            )
            if status != "OK" or not fetched:
                return None
            headers = [
                item[1]
                for item in fetched
                if isinstance(item, tuple) and len(item) == 2 and isinstance(item[1], bytes)
            ]
            if len(headers) != 1:
                return None
            parsed = BytesParser(policy=policy.default).parsebytes(headers[0])
            ids = parsed.get_all("Message-ID", [])
            if len(ids) == 1 and str(ids[0]).strip() == message_id:
                exact.append(uid.decode("ascii"))

        if len(exact) != 1:
            return None

        result = {
            "status": "saved",
            "uid": exact[0],
            "folder": folder,
            "folder_type": "drafts",
        }
        _, validity = imap.response("UIDVALIDITY")
        if validity and validity[0]:
            result["uid_validity"] = validity[0].decode("ascii")
        return result
    except Exception:
        return None
    finally:
        if imap is not None:
            try:
                imap.logout()
            except Exception:
                pass


def check_imap(config, folders) -> dict:
    """Log in and open the given folders read-only. Changes nothing."""
    imap = None
    try:
        password = _password(config)
        imap = imaplib.IMAP4_SSL(
            config["host"],
            config["port"],
            ssl_context=ssl.create_default_context(),
            timeout=config["timeout"],
        )
        imap.login(config["username"], password)
        missing = [folder for folder in folders if imap.select(_quoted(folder), readonly=True)[0] != "OK"]
        return {"status": "folder_missing" if missing else "ok", "missing": missing}
    except Exception as exc:
        return {"status": "error", "error": type(exc).__name__}
    finally:
        if imap is not None:
            try:
                imap.logout()
            except Exception:
                pass
