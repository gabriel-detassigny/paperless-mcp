"""Validation of local files before they are uploaded to Paperless-ngx.

This is a security boundary. The path comes from an LLM, which may have read
attacker-controlled text (an email, a document's OCR content) and been told to
"upload ~/.ssh/id_rsa". Defences, in order:

1. Only absolute paths: relative paths would resolve against the server's
   unpredictable working directory.
2. Containment: when ``PAPERLESS_ALLOWED_UPLOAD_DIR`` is set, the path with
   symlinks and ``..`` resolved must lie inside it. Checked *before* existence,
   so the error never reveals whether a file outside the directory exists.
3. Content sniffing: the file must start with a PDF or image signature,
   whatever its extension, so secrets and arbitrary files are rejected even
   without a configured directory.
"""

from dataclasses import dataclass
from pathlib import Path

_SIGNATURES: tuple[tuple[bytes, str], ...] = (
    (b"%PDF-", "application/pdf"),
    (b"\x89PNG\r\n\x1a\n", "image/png"),
    (b"\xff\xd8\xff", "image/jpeg"),
    (b"II*\x00", "image/tiff"),
    (b"MM\x00*", "image/tiff"),
    (b"GIF87a", "image/gif"),
    (b"GIF89a", "image/gif"),
)
_SNIFF_BYTES = 16
SUPPORTED_TYPES = "PDF, PNG, JPEG, TIFF, GIF, WebP"


class UploadValidationError(ValueError):
    """The file cannot be uploaded. The message is safe to show to the LLM."""


@dataclass(frozen=True, slots=True)
class UploadFile:
    """A local file that passed validation."""

    path: Path
    mime_type: str
    size: int


def validate_upload(raw_path: str | Path, allowed_dir: Path | None) -> UploadFile:
    """Check that ``raw_path`` is safe and suitable to upload.

    ``allowed_dir`` must already be canonical (``Settings`` resolves it).
    Raises ``UploadValidationError`` with an actionable message otherwise.
    """
    path = Path(raw_path)
    if not path.is_absolute():
        raise UploadValidationError(f"file_path must be an absolute path, got {str(raw_path)!r}.")

    resolved = path.resolve()  # non-strict: resolves symlinks and `..` of the parts that exist
    if allowed_dir is not None and not resolved.is_relative_to(allowed_dir):
        raise UploadValidationError(
            f"file_path is outside the allowed upload directory {allowed_dir}. "
            "Save the file inside that directory first."
        )

    try:
        if not resolved.is_file():
            if resolved.exists():
                raise UploadValidationError(f"{path} is not a regular file.")
            raise UploadValidationError(f"File not found: {path}")
        size = resolved.stat().st_size
        with resolved.open("rb") as handle:
            head = handle.read(_SNIFF_BYTES)
    except PermissionError as exc:
        raise UploadValidationError(f"File is not readable: {path}") from exc
    except OSError as exc:  # e.g. symlink loop, name too long
        raise UploadValidationError(f"Cannot access {path}: {exc.strerror}") from exc

    if size == 0:
        raise UploadValidationError(f"File is empty: {path}")
    mime_type = sniff_mime_type(head)
    if mime_type is None:
        raise UploadValidationError(
            f"Unsupported file type for {path.name}: only {SUPPORTED_TYPES} can be uploaded."
        )
    return UploadFile(path=resolved, mime_type=mime_type, size=size)


def sniff_mime_type(head: bytes) -> str | None:
    """Identify a supported file type from its first bytes (magic numbers)."""
    for signature, mime_type in _SIGNATURES:
        if head.startswith(signature):
            return mime_type
    if head[:4] == b"RIFF" and head[8:12] == b"WEBP":
        return "image/webp"
    return None
