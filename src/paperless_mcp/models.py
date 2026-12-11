"""Domain models for Paperless-ngx API data and tool results.

API models parse Paperless JSON responses and deliberately keep only the
fields an LLM needs: unknown fields are ignored, which keeps tool output small.
"""

from datetime import date, datetime
from typing import Annotated

from pydantic import BaseModel, ConfigDict, Field, NonNegativeInt, PositiveInt


class _ApiModel(BaseModel):
    """Base for models parsed from Paperless responses: ignore unknown fields, immutable."""

    model_config = ConfigDict(extra="ignore", frozen=True)


# --------------------------------------------------------------------------- API objects


class Page[T](_ApiModel):
    """Paginated list envelope returned by every Paperless list endpoint."""

    count: int
    next: str | None = None
    results: list[T]


class Tag(_ApiModel):
    id: int
    name: str
    document_count: int = 0


class Correspondent(_ApiModel):
    id: int
    name: str
    document_count: int = 0
    last_correspondence: date | None = None


class SearchHit(_ApiModel):
    """Relevance information Paperless attaches to full-text search results."""

    score: float
    rank: int
    highlights: str = Field(
        default="",
        description="Content excerpt; matched terms are wrapped in <span> tags.",
    )


class DocumentSummary(_ApiModel):
    """A document without its OCR text: cheap to return in bulk."""

    id: int
    title: str
    created: date
    correspondent: int | None = Field(default=None, description="Correspondent ID.")
    document_type: int | None = Field(default=None, description="Document type ID.")
    tags: list[int] = Field(default_factory=list, description="Tag IDs.")
    archive_serial_number: int | None = None
    original_file_name: str | None = None
    page_count: int | None = None
    search_hit: SearchHit | None = Field(default=None, validation_alias="__search_hit__")


class Document(DocumentSummary):
    """A document including its full OCR text (``content``)."""

    content: str = ""
    added: datetime | None = None
    modified: datetime | None = None
    mime_type: str | None = None


class Task(_ApiModel):
    """A Paperless background task (API v9 shape), e.g. consumption of an upload."""

    task_id: str
    status: str = Field(description="PENDING, STARTED, SUCCESS, FAILURE or REVOKED.")
    task_file_name: str | None = None
    result: str | None = None
    related_document: int | None = None
    date_done: datetime | None = None


# --------------------------------------------------------------------------- queries

SUMMARY_FIELDS = (
    "id",
    "title",
    "created",
    "correspondent",
    "document_type",
    "tags",
    "archive_serial_number",
    "original_file_name",
    "page_count",
)
"""Fields requested via ``?fields=`` for searches, so Paperless skips sending OCR text."""


class DocumentQuery(BaseModel):
    """Search/filter criteria for ``GET /api/documents/``."""

    model_config = ConfigDict(frozen=True)

    query: str | None = None
    tag_ids: list[int] = Field(default_factory=list)
    correspondent_id: int | None = None
    document_type_id: int | None = None
    created_from: date | None = None
    created_to: date | None = None
    page: PositiveInt = 1
    page_size: Annotated[int, Field(ge=1, le=100)] = 25

    def to_params(self) -> dict[str, str | int]:
        """Translate to Paperless query parameters (filter names from its DocumentFilterSet)."""
        params: dict[str, str | int] = {
            "page": self.page,
            "page_size": self.page_size,
            "fields": ",".join(SUMMARY_FIELDS),
        }
        if self.query:
            params["query"] = self.query
        else:
            # Full-text queries are ranked by relevance; plain filtering gets newest first.
            params["ordering"] = "-created"
        if self.tag_ids:
            params["tags__id__all"] = ",".join(str(t) for t in self.tag_ids)
        if self.correspondent_id is not None:
            params["correspondent__id"] = self.correspondent_id
        if self.document_type_id is not None:
            params["document_type__id"] = self.document_type_id
        if self.created_from is not None:
            params["created__gte"] = self.created_from.isoformat()
        if self.created_to is not None:
            params["created__lte"] = self.created_to.isoformat()
        return params


class DocumentUpload(BaseModel):
    """Metadata to apply to an uploaded document (form fields of ``post_document``)."""

    model_config = ConfigDict(frozen=True)

    title: str | None = None
    correspondent_id: int | None = None
    document_type_id: int | None = None
    tag_ids: list[int] = Field(default_factory=list)
    created: date | None = None

    def to_form_data(self) -> dict[str, str | list[str]]:
        """Multipart form fields; ``tags`` is repeated once per tag, as Paperless expects."""
        data: dict[str, str | list[str]] = {}
        if self.title:
            data["title"] = self.title
        if self.correspondent_id is not None:
            data["correspondent"] = str(self.correspondent_id)
        if self.document_type_id is not None:
            data["document_type"] = str(self.document_type_id)
        if self.tag_ids:
            data["tags"] = [str(tag_id) for tag_id in self.tag_ids]
        if self.created is not None:
            data["created"] = self.created.isoformat()
        return data


# --------------------------------------------------------------------------- tool results


class DocumentSearchResult(BaseModel):
    """One page of document search results."""

    total: int = Field(description="Total number of matching documents across all pages.")
    page: int
    page_size: int
    has_more: bool = Field(description="True if another page of results exists.")
    documents: list[DocumentSummary]


class DocumentContent(BaseModel):
    """A document's metadata plus a window of its OCR text."""

    document: DocumentSummary
    content: str = Field(description="OCR text, starting at `offset`.")
    offset: NonNegativeInt
    total_chars: int = Field(description="Length of the full OCR text.")
    truncated: bool = Field(
        description="True if more text follows; call again with offset=offset+len(content).",
    )


class UploadAccepted(BaseModel):
    """Paperless accepted the file and queued it for consumption."""

    task_id: str = Field(description="Pass to get_upload_status to follow processing.")
    file_name: str
    size_bytes: int
    mime_type: str


class UploadStatus(BaseModel):
    """Progress of a document upload's consumption."""

    task_id: str
    status: str = Field(description="PENDING, STARTED, SUCCESS, FAILURE or REVOKED.")
    done: bool = Field(description="True once processing finished, successfully or not.")
    document_id: int | None = Field(
        default=None, description="ID of the created document, once status is SUCCESS."
    )
    message: str | None = Field(
        default=None, description="Result or error reported by Paperless (e.g. duplicate)."
    )
