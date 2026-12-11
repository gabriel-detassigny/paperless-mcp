"""Runtime configuration, loaded from environment variables (and an optional ``.env`` file)."""

from pathlib import Path

from pydantic import DirectoryPath, Field, HttpUrl, SecretStr, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    """Validated server settings.

    Every field maps to an environment variable with the ``PAPERLESS_`` prefix,
    e.g. ``url`` <- ``PAPERLESS_URL``. Instantiating this class raises a
    ``pydantic.ValidationError`` if anything is missing or malformed, so the
    server fails fast at startup instead of on the first tool call.
    """

    model_config = SettingsConfigDict(
        env_prefix="PAPERLESS_",
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
        frozen=True,
    )

    url: HttpUrl = Field(
        description="Base URL of the Paperless-ngx instance, e.g. https://paperless.example.com",
    )
    token: SecretStr = Field(
        min_length=1,
        description="Paperless-ngx API token (Settings -> My Profile -> API Auth Token).",
    )
    allowed_upload_dir: DirectoryPath | None = Field(
        default=None,
        description=(
            "If set, uploads are restricted to files inside this existing directory "
            "(symlinks resolved). Strongly recommended."
        ),
    )

    timeout: float = Field(
        default=30.0,
        gt=0,
        description="Timeout in seconds for each HTTP request to Paperless-ngx.",
    )

    @field_validator("allowed_upload_dir")
    @classmethod
    def _resolve_upload_dir(cls, value: Path | None) -> Path | None:
        # Canonicalise once at startup so later containment checks compare
        # real, absolute paths (defeats `..` segments and symlink tricks).
        return value.resolve(strict=True) if value is not None else None
