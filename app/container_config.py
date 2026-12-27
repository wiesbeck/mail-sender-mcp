from email.errors import HeaderParseError
from email.headerregistry import Address
from pathlib import Path
from typing import Literal

import yaml
from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator, model_validator


class ConfigurationError(ValueError):
    """The configuration is missing or unsafe to use."""


class SettingsModel(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)


class SigningSettings(SettingsModel):
    certificate_file: str = Field(min_length=1)
    password_file: str = Field(min_length=1)
    intermediate_file: str | None = Field(default=None, min_length=1)
    trust_bundle_file: str | None = Field(default=None, min_length=1)
    enabled: Literal[True] = True
    policy: Literal["always"] = "always"


class Identity(SettingsModel):
    name: str
    email: str
    signature: str | None = None
    signing: SigningSettings | None = None

    @field_validator("email")
    @classmethod
    def validate_email(cls, value):
        try:
            address = Address(addr_spec=value)
        except (ValueError, HeaderParseError):
            raise ValueError("An identity must have a valid email address") from None
        if not address.username or not address.domain:
            raise ValueError("An identity must have a complete email address")
        return address.addr_spec


class Folders(SettingsModel):
    drafts: str = Field(min_length=1)
    sent: str | None = Field(default=None, min_length=1)


class ImapSettings(SettingsModel):
    host: str = Field(min_length=1)
    port: int = Field(default=993, ge=1, le=65535)
    username: str = Field(min_length=1)
    password_file: str = Field(min_length=1)
    timeout: int = Field(default=10, ge=1, le=60)
    folders: Folders


class SmtpSettings(SettingsModel):
    host: str = Field(min_length=1)
    port: int = Field(default=465, ge=1, le=65535)
    username: str = Field(min_length=1)
    password_file: str = Field(min_length=1)
    timeout: int = Field(default=10, ge=1, le=60)
    tls_mode: Literal["implicit", "starttls"] = "implicit"
    archive_bcc_header: bool = True


class SendPolicy(SettingsModel):
    send_enabled: bool = True
    operator_approval: bool = True
    approval_for_all: bool = True
    approval_for_untrusted: bool = True
    approval_for_bcc: bool = True
    hourly_limit: int = Field(default=10, ge=1)
    daily_limit: int = Field(default=30, ge=1)
    max_recipients: int = Field(default=10, ge=1)
    approval_above: int = Field(default=3, ge=1)
    expiry_minutes: int = Field(default=60, ge=1)
    trusted_recipients: list[str] = Field(default_factory=list)

    @field_validator("trusted_recipients")
    @classmethod
    def validate_trusted_recipients(cls, values):
        return [Identity.validate_email(value) for value in values]


class ForwardingSettings(SettingsModel):
    folder: str = Field(default="INBOX", min_length=1)
    max_age_hours: int = Field(default=24, ge=1, le=168)


class AccessSettings(SettingsModel):
    direct_token_file: str | None = Field(default=None, min_length=1)
    tunnel_token_file: str | None = Field(default=None, min_length=1)
    allowed_hosts: list[str] = Field(default_factory=list)
    allowed_origins: list[str] = Field(default_factory=list)

    @field_validator("allowed_hosts", "allowed_origins")
    @classmethod
    def validate_allowlist(cls, values):
        if any(not value or "*" in value or any(char.isspace() for char in value) for value in values):
            raise ValueError("Host and Origin allowlists require explicit values")
        return values

    @model_validator(mode="after")
    def require_an_access_method(self):
        if not self.direct_token_file and not self.tunnel_token_file:
            raise ValueError("Configure at least one access token file")
        return self


class ContainerSettings(SettingsModel):
    version: Literal[1]
    mode: Literal["drafts", "send"] = "drafts"
    default_identity: str
    identities: dict[str, Identity] = Field(min_length=1)
    imap: ImapSettings
    access: AccessSettings
    smtp: SmtpSettings | None = None
    security: SendPolicy = Field(default_factory=SendPolicy)
    forwarding: ForwardingSettings | None = None

    @model_validator(mode="after")
    def require_configured_default(self):
        if self.default_identity not in self.identities:
            raise ValueError("The default identity must exist in identities")
        if self.mode == "send":
            if self.smtp is None or self.imap.folders.sent is None:
                raise ValueError("Send mode requires SMTP and an IMAP Sent folder")
        if self.forwarding is not None and not (
            self.mode == "send"
            and self.security.operator_approval
            and self.security.approval_for_untrusted
        ):
            raise ValueError("Forwarding requires send mode and operator approval for untrusted recipients")
        return self


def load_settings(path: Path) -> ContainerSettings:
    try:
        raw = yaml.safe_load(path.read_text(encoding="utf-8"))
        return ContainerSettings.model_validate(raw)
    except FileNotFoundError:
        raise ConfigurationError("Settings file missing. Copy config.example.yaml and fill it in.") from None
    except (OSError, UnicodeError, yaml.YAMLError, ValidationError):
        raise ConfigurationError("Invalid settings. Check the YAML against config.example.yaml.") from None


def read_secret(path: str, label: str) -> str:
    try:
        value = Path(path).read_text(encoding="utf-8").rstrip("\r\n")
    except (OSError, UnicodeError):
        raise ConfigurationError(f"Cannot read the {label} file.") from None
    if not value:
        raise ConfigurationError(f"The {label} file is empty.")
    return value


def read_token(path: str | None, label: str) -> bytes | None:
    if path is None:
        return None
    token = read_secret(path, label)
    if len(token) < 32 or not all("!" <= char <= "~" for char in token):
        raise ConfigurationError(f"The {label} must contain at least 32 visible ASCII characters.")
    return token.encode("ascii")
