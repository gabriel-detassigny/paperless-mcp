"""Tests for ``Settings`` environment loading and validation."""

from pathlib import Path

import pytest
from pydantic import ValidationError

from paperless_mcp.config import Settings


@pytest.mark.usefixtures("base_env")
def test_loads_required_values_from_env() -> None:
    settings = Settings()

    assert str(settings.url) == "https://paperless.example.test/"
    assert settings.token.get_secret_value() == "test-token"
    assert settings.allowed_upload_dir is None


@pytest.mark.usefixtures("base_env")
def test_token_is_masked_in_repr() -> None:
    settings = Settings()

    assert "test-token" not in repr(settings)
    assert "test-token" not in str(settings.model_dump())


def test_missing_required_values_raise() -> None:
    with pytest.raises(ValidationError) as exc_info:
        Settings()

    missing = {err["loc"][0] for err in exc_info.value.errors() if err["type"] == "missing"}
    assert missing == {"url", "token"}


@pytest.mark.usefixtures("base_env")
@pytest.mark.parametrize("bad_url", ["not-a-url", "ftp://paperless.example.test", ""])
def test_rejects_invalid_url(monkeypatch: pytest.MonkeyPatch, bad_url: str) -> None:
    monkeypatch.setenv("PAPERLESS_URL", bad_url)

    with pytest.raises(ValidationError, match="url"):
        Settings()


@pytest.mark.usefixtures("base_env")
def test_rejects_empty_token(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("PAPERLESS_TOKEN", "")

    with pytest.raises(ValidationError, match="token"):
        Settings()


@pytest.mark.usefixtures("base_env")
def test_upload_dir_is_resolved_to_canonical_path(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    real = tmp_path / "inbox"
    real.mkdir()
    link = tmp_path / "inbox-link"
    link.symlink_to(real, target_is_directory=True)
    monkeypatch.setenv("PAPERLESS_ALLOWED_UPLOAD_DIR", str(link / ".." / "inbox-link"))

    settings = Settings()

    assert settings.allowed_upload_dir == real.resolve()


@pytest.mark.usefixtures("base_env")
def test_upload_dir_must_exist(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setenv("PAPERLESS_ALLOWED_UPLOAD_DIR", str(tmp_path / "missing"))

    with pytest.raises(ValidationError, match="allowed_upload_dir"):
        Settings()


@pytest.mark.usefixtures("base_env")
def test_reads_dotenv_file_from_working_directory(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.delenv("PAPERLESS_TOKEN")
    (tmp_path / ".env").write_text("PAPERLESS_TOKEN=from-dotenv\n", encoding="utf-8")

    assert Settings().token.get_secret_value() == "from-dotenv"


@pytest.mark.usefixtures("base_env")
def test_settings_are_immutable() -> None:
    settings = Settings()

    with pytest.raises(ValidationError):
        settings.token = "changed"  # type: ignore[misc, assignment]


@pytest.mark.usefixtures("base_env")
def test_timeout_defaults_and_validates(monkeypatch: pytest.MonkeyPatch) -> None:
    assert Settings().timeout == 30.0

    monkeypatch.setenv("PAPERLESS_TIMEOUT", "0")
    with pytest.raises(ValidationError, match="timeout"):
        Settings()
