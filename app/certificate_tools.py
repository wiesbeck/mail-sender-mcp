"""Read-only health checks for configured S/MIME signers."""

import subprocess
import tempfile
from datetime import datetime, timezone
from pathlib import Path

from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.serialization import pkcs12
from mcp.types import ToolAnnotations

from signing import create_signature, load_signer


def expiry_status(days):
    if days < 0: return "expired"
    if days <= 7: return "critical"
    if days <= 14: return "urgent"
    if days <= 30: return "warning"
    if days <= 90: return "renewal_upcoming"
    return "ok"


def certificate_status(identity, sender):
    email = sender["email"]
    settings = sender.get("signing", {})
    result = {"identity": identity, "email": email, "status": "error", "signing_ready": False,
              "chain_trusted": False, "revocation_checked": False}
    stage = "pkcs12"
    try:
        password = Path(settings["password_file"]).read_bytes().rstrip(b"\r\n")
        _, cert, _ = pkcs12.load_key_and_certificates(Path(settings["certificate_file"]).read_bytes(), password)
        if cert is None:
            raise ValueError("Certificate missing")
        now = datetime.now(timezone.utc)
        days = (cert.not_valid_after_utc - now).days
        result.update({"subject": cert.subject.rfc4514_string(), "issuer": cert.issuer.rfc4514_string(),
                       "valid_from": cert.not_valid_before_utc.isoformat(), "valid_until": cert.not_valid_after_utc.isoformat(),
                       "remaining_days": days, "expiry_status": expiry_status(days),
                       "sha256_fingerprint": cert.fingerprint(hashes.SHA256()).hex()})
        stage = "signer_validation"
        key, cert, chain = load_signer(email, settings)
        result["key_type"] = type(key).__name__
        result["key_size"] = getattr(key, "key_size", None)
        result["chain_certificates"] = len(chain)
        stage = "signature_creation"
        data = b"Mail Sender MCP certificate health test\r\n"
        signature = create_signature(data, key, cert, chain)
        stage = "trust_verification"
        with tempfile.TemporaryDirectory() as tmp:
            content, cms = Path(tmp) / "content.txt", Path(tmp) / "signature.der"
            content.write_bytes(data)
            cms.write_bytes(signature)
            command = ["openssl", "cms", "-verify", "-binary", "-inform", "DER", "-in", str(cms),
                       "-content", str(content), "-verify_email", email, "-out", "/dev/null"]
            if settings.get("trust_bundle_file"):
                command.extend(["-CAfile", settings["trust_bundle_file"]])
            checked = subprocess.run(command, capture_output=True, timeout=15)
        if checked.returncode:
            result["status"] = "trust_error"
            return result
        result.update({"chain_trusted": True, "signing_ready": True, "status": expiry_status(days)})
    except Exception as exc:
        result.update({"status": "error", "error_stage": stage, "error_type": type(exc).__name__})
    return result


def register_certificate_tools(mcp, config):
    @mcp.tool(annotations=ToolAnnotations(readOnlyHint=True, destructiveHint=False, idempotentHint=True, openWorldHint=False))
    def list_certificates() -> dict:
        """Check configured S/MIME certificates and signing readiness. No email is sent."""
        certificates = []
        for identity, sender in config.get("identities", {}).items():
            settings = sender.get("signing", {})
            if settings.get("enabled"):
                certificates.append(certificate_status(identity, sender))
        return {"certificates": certificates}
