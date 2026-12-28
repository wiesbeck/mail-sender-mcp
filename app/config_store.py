"""Settings and secrets saved by the web console, with the mounted file as fallback."""

import hashlib
import os
from pathlib import Path
from uuid import uuid4

import yaml

from container_config import ConfigurationError, ContainerSettings, load_settings


def write_private(path: Path, data: bytes):
    """Replace a file atomically, readable by the owner only."""
    part = path.with_name(f".{path.name}.{uuid4().hex}")
    try:
        with open(os.open(part, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "wb") as stream:
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(part, path)
    finally:
        part.unlink(missing_ok=True)


class ConfigStore:
    def __init__(self, mounted: Path, root: Path):
        self.mounted = mounted
        self.root = root
        self.managed = root / "settings.yaml"
        self.files = root / "files"

    @classmethod
    def from_env(cls):
        return cls(
            Path(os.environ.get("MAIL_SENDER_CONFIG", "/config/settings.yaml")),
            Path(os.environ.get("MAIL_SENDER_CONSOLE_DIR", "/data/console")),
        )

    def prepare(self):
        try:
            for folder in (self.root, self.files):
                folder.mkdir(mode=0o700, parents=True, exist_ok=True)
                folder.chmod(0o700)
        except OSError:
            raise ConfigurationError(f"Cannot write to {self.root}. Mount a writable data directory.") from None

    @property
    def active(self) -> Path:
        return self.managed if self.managed.exists() else self.mounted

    def load(self) -> ContainerSettings:
        return load_settings(self.active)

    def revision(self) -> str:
        """Identify the active settings so a stale form cannot overwrite newer ones."""
        try:
            return hashlib.sha256(self.active.read_bytes()).hexdigest()
        except OSError:
            return ""

    def add_file(self, label: str, data: bytes) -> str:
        """Store a secret under a new name. It takes effect once the settings refer to it."""
        path = self.files / f"{label}-{uuid4().hex}"
        write_private(path, data)
        return str(path)

    def save(self, settings: ContainerSettings):
        text = yaml.safe_dump(settings.model_dump(exclude_none=True), allow_unicode=True, sort_keys=False)
        write_private(self.managed, text.encode("utf-8"))

    def reset(self):
        self.managed.unlink(missing_ok=True)

    def remove_unused_files(self, in_use=()):
        """Delete secrets that neither the active settings nor the given ones refer to."""
        try:
            text = self.active.read_text(encoding="utf-8")
        except (OSError, UnicodeError):
            return
        text += "".join(repr(settings.model_dump()) for settings in in_use)
        for path in self.files.iterdir():
            if path.name not in text:
                path.unlink(missing_ok=True)
