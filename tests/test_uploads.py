"""Tests for the upload path validation security boundary."""

import os
from pathlib import Path

import pytest

from paperless_mcp.uploads import UploadValidationError, sniff_mime_type, validate_upload

PDF_BYTES = b"%PDF-1.7\n%\xe2\xe3\xcf\xd3\n1 0 obj\n"


@pytest.fixture
def inbox(tmp_path: Path) -> Path:
    directory = tmp_path / "inbox"
    directory.mkdir()
    return directory.resolve()


@pytest.fixture
def outside(tmp_path: Path) -> Path:
    directory = tmp_path / "outside"
    directory.mkdir()
    return directory.resolve()


def write(path: Path, content: bytes = PDF_BYTES) -> Path:
    path.write_bytes(content)
    return path


# --------------------------------------------------------------------------- accepted


def test_accepts_pdf_inside_allowed_dir(inbox: Path) -> None:
    pdf = write(inbox / "invoice.pdf")

    upload = validate_upload(str(pdf), inbox)

    assert upload.path == pdf
    assert upload.mime_type == "application/pdf"
    assert upload.size == len(PDF_BYTES)


def test_accepts_nested_subdirectory(inbox: Path) -> None:
    (inbox / "2026" / "q3").mkdir(parents=True)
    pdf = write(inbox / "2026" / "q3" / "invoice.pdf")

    assert validate_upload(pdf, inbox).path == pdf


def test_accepts_any_location_when_no_dir_configured(outside: Path) -> None:
    pdf = write(outside / "invoice.pdf")

    assert validate_upload(pdf, None).path == pdf


def test_symlink_inside_dir_to_file_inside_dir_is_allowed(inbox: Path) -> None:
    pdf = write(inbox / "real.pdf")
    (inbox / "alias.pdf").symlink_to(pdf)

    assert validate_upload(inbox / "alias.pdf", inbox).path == pdf


# --------------------------------------------------------------------------- containment


def test_rejects_relative_path(inbox: Path) -> None:
    with pytest.raises(UploadValidationError, match="absolute path"):
        validate_upload("inbox/invoice.pdf", inbox)


def test_rejects_file_outside_allowed_dir(inbox: Path, outside: Path) -> None:
    pdf = write(outside / "invoice.pdf")

    with pytest.raises(UploadValidationError, match="outside the allowed upload directory"):
        validate_upload(pdf, inbox)


def test_outside_dir_error_does_not_reveal_existence(inbox: Path, outside: Path) -> None:
    """Same answer for an existing and a missing file: no filesystem probing oracle."""
    existing = write(outside / "secret.pdf")
    missing = outside / "missing.pdf"

    errors = []
    for path in (existing, missing):
        with pytest.raises(UploadValidationError) as exc_info:
            validate_upload(path, inbox)
        errors.append(str(exc_info.value))

    assert errors[0] == errors[1]


def test_rejects_dot_dot_traversal(inbox: Path, outside: Path) -> None:
    write(outside / "invoice.pdf")

    with pytest.raises(UploadValidationError, match="outside the allowed upload directory"):
        validate_upload(f"{inbox}/../outside/invoice.pdf", inbox)


def test_rejects_symlink_escaping_allowed_dir(inbox: Path, outside: Path) -> None:
    target = write(outside / "secret.pdf")
    (inbox / "innocent.pdf").symlink_to(target)

    with pytest.raises(UploadValidationError, match="outside the allowed upload directory"):
        validate_upload(inbox / "innocent.pdf", inbox)


def test_rejects_symlinked_directory_escaping_allowed_dir(inbox: Path, outside: Path) -> None:
    write(outside / "secret.pdf")
    (inbox / "sub").symlink_to(outside, target_is_directory=True)

    with pytest.raises(UploadValidationError, match="outside the allowed upload directory"):
        validate_upload(inbox / "sub" / "secret.pdf", inbox)


def test_rejects_sibling_with_common_prefix(tmp_path: Path, inbox: Path) -> None:
    """/x/inbox-evil must not count as inside /x/inbox (string-prefix bug)."""
    evil = tmp_path / "inbox-evil"
    evil.mkdir()
    pdf = write(evil / "invoice.pdf")

    with pytest.raises(UploadValidationError, match="outside the allowed upload directory"):
        validate_upload(pdf, inbox)


# --------------------------------------------------------------------------- file checks


def test_rejects_missing_file(inbox: Path) -> None:
    with pytest.raises(UploadValidationError, match="File not found"):
        validate_upload(inbox / "missing.pdf", inbox)


def test_rejects_directory(inbox: Path) -> None:
    (inbox / "folder.pdf").mkdir()

    with pytest.raises(UploadValidationError, match="not a regular file"):
        validate_upload(inbox / "folder.pdf", inbox)


def test_rejects_empty_file(inbox: Path) -> None:
    empty = write(inbox / "empty.pdf", b"")

    with pytest.raises(UploadValidationError, match="empty"):
        validate_upload(empty, inbox)


def test_rejects_non_document_with_pdf_extension(inbox: Path) -> None:
    fake = write(inbox / "id_rsa.pdf", b"-----BEGIN OPENSSH PRIVATE KEY-----\n")

    with pytest.raises(UploadValidationError, match="Unsupported file type"):
        validate_upload(fake, inbox)


@pytest.mark.skipif(os.geteuid() == 0, reason="root can read any file")
def test_rejects_unreadable_file(inbox: Path) -> None:
    pdf = write(inbox / "locked.pdf")
    pdf.chmod(0)
    try:
        with pytest.raises(UploadValidationError, match="not readable"):
            validate_upload(pdf, inbox)
    finally:
        pdf.chmod(0o600)


# --------------------------------------------------------------------------- sniffing


@pytest.mark.parametrize(
    ("head", "mime_type"),
    [
        (b"%PDF-1.4", "application/pdf"),
        (b"\x89PNG\r\n\x1a\n\x00\x00", "image/png"),
        (b"\xff\xd8\xff\xe0\x00\x10JFIF", "image/jpeg"),
        (b"II*\x00\x08\x00", "image/tiff"),
        (b"MM\x00*\x00\x00", "image/tiff"),
        (b"GIF89a\x01\x00", "image/gif"),
        (b"RIFF\x24\x00\x00\x00WEBPVP8 ", "image/webp"),
        (b"RIFF\x24\x00\x00\x00WAVEfmt ", None),
        (b"PK\x03\x04", None),
        (b"", None),
    ],
)
def test_sniff_mime_type(head: bytes, mime_type: str | None) -> None:
    assert sniff_mime_type(head) == mime_type
