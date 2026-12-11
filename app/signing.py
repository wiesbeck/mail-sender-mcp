"""S/MIME signing and certificate validation for configured identities."""

from datetime import datetime, timezone
from pathlib import Path
import subprocess

from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.serialization import pkcs12, pkcs7
from cryptography.x509.oid import NameOID, ExtendedKeyUsageOID


def load_signer(email, signing_settings):
    settings = signing_settings or {}
    cert_path = settings.get("certificate_file")
    password_path = settings.get("password_file")
    if not cert_path or not password_path:
        raise ValueError("Signing certificate and password files are required")
    password = Path(password_path).read_bytes().rstrip(b"\r\n")
    key, cert, chain = pkcs12.load_key_and_certificates(Path(cert_path).read_bytes(), password)
    if key is None or cert is None:
        raise ValueError("Certificate or private key missing")
    now = datetime.now(timezone.utc)
    if not cert.not_valid_before_utc <= now <= cert.not_valid_after_utc:
        raise ValueError("Certificate expired or not yet valid")
    emails = []
    try:
        emails.extend(cert.extensions.get_extension_for_class(x509.SubjectAlternativeName).value.get_values_for_type(x509.RFC822Name))
    except x509.ExtensionNotFound:
        pass
    if not emails:
        emails.extend(a.value for a in cert.subject.get_attributes_for_oid(NameOID.EMAIL_ADDRESS))
    if email.casefold() not in {address.casefold() for address in emails}:
        raise ValueError("Certificate does not match sender address")
    try:
        if ExtendedKeyUsageOID.EMAIL_PROTECTION not in cert.extensions.get_extension_for_class(x509.ExtendedKeyUsage).value:
            raise ValueError("Certificate not valid for email protection")
    except x509.ExtensionNotFound:
        pass
    try:
        usage = cert.extensions.get_extension_for_class(x509.KeyUsage).value
        if not (usage.digital_signature or usage.content_commitment):
            raise ValueError("Certificate does not allow signing")
    except x509.ExtensionNotFound:
        pass
    key_bytes = key.public_key().public_bytes(serialization.Encoding.DER, serialization.PublicFormat.SubjectPublicKeyInfo)
    cert_bytes = cert.public_key().public_bytes(serialization.Encoding.DER, serialization.PublicFormat.SubjectPublicKeyInfo)
    if key_bytes != cert_bytes:
        raise ValueError("Private key does not match certificate")
    chain = list(chain or [])
    extra = settings.get("intermediate_file")
    if extra:
        intermediate = x509.load_pem_x509_certificate(Path(extra).read_bytes())
        if intermediate not in chain:
            chain.append(intermediate)
    return key, cert, chain


def create_signature(data, key, cert, chain):
    builder = pkcs7.PKCS7SignatureBuilder().set_data(data).add_signer(cert, key, hashes.SHA256())
    for item in chain:
        builder = builder.add_certificate(item)
    return builder.sign(serialization.Encoding.DER, [pkcs7.PKCS7Options.DetachedSignature, pkcs7.PKCS7Options.Binary])


def resolve_signing(sender, requested):
    settings = sender.get("signing")
    if settings is not None and (settings.get("enabled") is not True or settings.get("policy") != "always"):
        raise ValueError("Invalid S/MIME signing configuration")
    signing_enabled = settings is not None
    if requested is not None and requested != signing_enabled:
        raise ValueError("Prepared S/MIME option does not match the configured identity")
    return signing_enabled


def _verify_signed(message_bytes, email, settings):
    command = ["openssl", "cms", "-verify", "-inform", "SMIME",
               "-verify_email", email, "-out", "/dev/null"]
    if bundle := settings.get("trust_bundle_file"):
        command.extend(["-CAfile", bundle])
    result = subprocess.run(command, input=message_bytes, capture_output=True, timeout=15)
    if result.returncode:
        raise ValueError("Serialized S/MIME signature or certificate chain verification failed")


def sign_email(msg, sender_email, signing_settings):
    from copy import deepcopy
    from uuid import uuid4
    from email import policy
    from email.message import EmailMessage

    key, cert, chain = load_signer(sender_email, signing_settings)
    inner = deepcopy(msg)
    outer = EmailMessage(policy=policy.SMTP)
    for name, value in msg.items():
        if not (name.lower().startswith("content-") or name.lower() == "mime-version"):
            del inner[name]
            outer[name] = value
    content = inner.as_bytes()
    signature = create_signature(content, key, cert, chain)
    sig_part = EmailMessage(policy=policy.SMTP)
    sig_part.set_content(signature, maintype="application", subtype="pkcs7-signature", cte="base64")
    sig_part.add_header("Content-Disposition", "attachment", filename="smime.p7s")
    sig_part.set_param("name", "smime.p7s")
    boundary = "smime-" + uuid4().hex
    outer["MIME-Version"] = "1.0"
    outer["Content-Type"] = f'multipart/signed; protocol="application/pkcs7-signature"; micalg=sha-256; boundary="{boundary}"'
    headers = outer.as_bytes().split(b"\r\n\r\n", 1)[0]
    marker = b"--" + boundary.encode("ascii")
    wire = headers + b"\r\n\r\n" + marker + b"\r\n" + content + b"\r\n" + marker + b"\r\n" + sig_part.as_bytes() + b"\r\n" + marker + b"--\r\n"
    _verify_signed(wire, sender_email, signing_settings)
    return wire


def add_archive_bcc(wire_bytes, bcc):
    if not bcc:
        return wire_bytes
    from email import policy
    from email.headerregistry import Address
    from email.message import EmailMessage
    header = EmailMessage(policy=policy.SMTP)
    header["Bcc"] = tuple(Address(addr_spec=address) for address in bcc)
    return header.as_bytes().split(b"\r\n\r\n", 1)[0] + b"\r\n" + wire_bytes
