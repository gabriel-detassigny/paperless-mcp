"""Domain models for Paperless-ngx API data and tool results.

API models parse Paperless JSON responses and deliberately keep only the
fields an LLM needs: unknown fields are ignored, which keeps tool output small.
"""

import html
import re
from datetime import date, datetime
from typing import Annotated, Any, Literal, Self

from pydantic import BaseModel, ConfigDict, Field, NonNegativeInt, PositiveInt, model_validator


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
    parent: int | None = Field(default=None, description="Parent tag ID, for nested tags.")


class Correspondent(_ApiModel):
    id: int
    name: str
    document_count: int = 0
    last_correspondence: date | None = None


class DocumentType(_ApiModel):
    id: int
    name: str
    document_count: int = 0


SNIPPET_CHARS = 160
"""Maximum length of a search snippet: enough to judge relevance, cheap to repeat per hit."""

_HTML_TAG = re.compile(r"<[^>]+>")


class SearchHit(_ApiModel):
    """Relevance information Paperless attaches to full-text search results."""

    score: float
    rank: int
    highlights: str = Field(
        default="", description="HTML excerpt: <b> around matched terms, entities escaped."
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


LabelKind = Literal["tag", "correspondent", "document_type"]
"""The three kinds of metadata Paperless manages the same way (its "matching models")."""

LABEL_NOUNS: dict[LabelKind, str] = {
    "tag": "tag",
    "correspondent": "correspondent",
    "document_type": "document type",
}

MAX_LABEL_NAME = 128
"""Longest name Paperless stores for a tag, correspondent or document type."""


class LabelDetail(_ApiModel):
    """A tag, correspondent or document type from its detail endpoint.

    ``is_inbox_tag``, ``parent`` and ``children`` only exist for tags; they default
    to "none" for the other kinds.
    """

    id: int
    name: str
    document_count: int = Field(
        default=0, description="Documents visible to this token; trashed ones are not counted."
    )
    is_inbox_tag: bool = False
    parent: int | None = None
    children: list[Any] = Field(default_factory=list, description="Child tags (nested objects).")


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


# A plain alias (not `type X = ...`) so tool schemas inline the enum instead of a $ref.
SortOrder = Literal["relevance", "newest", "oldest"]


class DocumentQuery(BaseModel):
    """Search/filter criteria for ``GET /api/documents/``."""

    model_config = ConfigDict(frozen=True)

    query: str | None = None
    tag_ids: list[int] = Field(default_factory=list)
    correspondent_id: int | None = None
    document_type_id: int | None = None
    created_from: date | None = None
    created_to: date | None = None
    sort: SortOrder | None = None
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
        # Default: full-text queries are ranked by relevance, plain filtering is newest first.
        # Relevance needs a query to rank by; without one it falls back to newest.
        sort = self.sort or ("relevance" if self.query else "newest")
        if sort != "relevance" or not self.query:
            params["ordering"] = "created" if sort == "oldest" else "-created"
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


ClearableField = Literal["correspondent", "document_type", "archive_serial_number"]

MAX_ASN = 0xFFFF_FFFF
"""Largest archive serial number Paperless accepts."""


class DocumentChanges(BaseModel):
    """Requested metadata edits for ``PATCH /api/documents/{id}/``.

    Validated on construction: at least one change, and no contradictions.
    """

    model_config = ConfigDict(frozen=True)

    title: Annotated[str, Field(min_length=1, max_length=128)] | None = None
    correspondent_id: PositiveInt | None = None
    document_type_id: PositiveInt | None = None
    created: date | None = None
    archive_serial_number: Annotated[int, Field(ge=0, le=MAX_ASN)] | None = None
    add_tag_ids: list[PositiveInt] = Field(default_factory=list)
    remove_tag_ids: list[PositiveInt] = Field(default_factory=list)
    clear: list[ClearableField] = Field(default_factory=list)

    @model_validator(mode="after")
    def _consistent(self) -> Self:
        values = (self.title, self.created, *(getattr(self, f) for f in _CLEARED_BY.values()))
        if all(v is None for v in values) and not (
            self.add_tag_ids or self.remove_tag_ids or self.clear
        ):
            raise ValueError("No changes requested.")
        if both := sorted(set(self.add_tag_ids) & set(self.remove_tag_ids)):
            raise ValueError(f"Tag IDs {both} are in both add_tag_ids and remove_tag_ids.")
        for name in self.clear:
            if getattr(self, _CLEARED_BY[name]) is not None:
                raise ValueError(f"{name} is both set and cleared.")
        return self

    def patch_for(self, current: DocumentSummary) -> dict[str, Any]:
        """The PATCH body: only fields whose value would actually change."""
        wanted: dict[str, Any] = {
            "title": self.title,
            "correspondent": self.correspondent_id,
            "document_type": self.document_type_id,
            "created": self.created,
            "archive_serial_number": self.archive_serial_number,
        }
        wanted = {field: value for field, value in wanted.items() if value is not None}
        wanted.update(dict.fromkeys(self.clear))
        patch = {
            field: value.isoformat() if isinstance(value, date) else value
            for field, value in wanted.items()
            if getattr(current, field) != value
        }
        # PATCH replaces the whole tag list: send the merged list, never a partial one.
        tags = [t for t in current.tags if t not in self.remove_tag_ids]
        tags += [t for t in dict.fromkeys(self.add_tag_ids) if t not in tags]
        if tags != current.tags:
            patch["tags"] = tags
        return patch


# Which setter field each `clear` entry contradicts.
_CLEARED_BY: dict[ClearableField, str] = {
    "correspondent": "correspondent_id",
    "document_type": "document_type_id",
    "archive_serial_number": "archive_serial_number",
}


# --------------------------------------------------------------------------- tool results


class Ref(BaseModel):
    """A tag, correspondent or document type referenced by a document."""

    id: int
    name: str | None = Field(description="None if the ID is not visible to this token.")


class SearchMatch(BaseModel):
    """Why a document matched a full-text query."""

    score: float = Field(description="Relevance score; higher is better.")
    snippet: str = Field(description="Plain-text excerpt of the OCR text around the match.")

    @classmethod
    def from_hit(cls, hit: SearchHit) -> "SearchMatch":
        return cls(score=hit.score, snippet=plain_snippet(hit.highlights))


def plain_snippet(fragment: str) -> str:
    """Paperless' HTML highlight fragment as short plain text."""
    text = " ".join(html.unescape(_HTML_TAG.sub("", fragment)).split())
    return text if len(text) <= SNIPPET_CHARS else text[: SNIPPET_CHARS - 1].rstrip() + "…"


class DocumentInfo(BaseModel):
    """A document's metadata with names resolved, so results read without ID lookups."""

    id: int
    title: str
    created: date
    correspondent: Ref | None = None
    document_type: Ref | None = None
    tags: list[Ref] = Field(default_factory=list)
    archive_serial_number: int | None = None
    original_file_name: str | None = None
    page_count: int | None = None
    match: SearchMatch | None = Field(default=None, description="Set for full-text results.")


class DocumentSearchResult(BaseModel):
    """One page of document search results."""

    total: int = Field(description="Total number of matching documents across all pages.")
    page: int
    page_size: int
    has_more: bool = Field(description="True if another page of results exists.")
    documents: list[DocumentInfo]


class DocumentContent(BaseModel):
    """A document's metadata plus a window of its OCR text."""

    document: DocumentInfo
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


class MetadataOverview(BaseModel):
    """Every tag, correspondent and document type: the ID lookup tables for filtering."""

    tags: list[Tag]
    correspondents: list[Correspondent]
    document_types: list[DocumentType]


class LabelChange(BaseModel):
    """Result of create_label, rename_label and delete_label."""

    kind: LabelKind
    id: int
    name: str
    parent_tag_id: int | None = None
    change: str = Field(description="What happened, with the values needed to undo it.")


class DocumentUpdate(BaseModel):
    """Result of update_document."""

    document: DocumentInfo = Field(description="The document after the update.")
    changes: list[str] = Field(
        description="What changed, as 'field: before -> after'. Empty if nothing differed."
    )


def describe_changes(before: DocumentInfo, after: DocumentInfo) -> list[str]:
    """Human-readable before/after lines for every field that differs."""
    changes = [
        f"{field}: {_show(getattr(before, field))} -> {_show(getattr(after, field))}"
        for field in ("title", "correspondent", "document_type", "created", "archive_serial_number")
        if getattr(before, field) != getattr(after, field)
    ]
    added = [_show(t) for t in after.tags if t.id not in {b.id for b in before.tags}]
    removed = [_show(t) for t in before.tags if t.id not in {a.id for a in after.tags}]
    if added or removed:
        changes.append("tags: " + ", ".join([f"+{t}" for t in added] + [f"-{t}" for t in removed]))
    return changes


def _show(value: object) -> str:
    if value is None:
        return "none"
    if isinstance(value, Ref):
        return f"{value.name} ({value.id})" if value.name else f"#{value.id}"
    if isinstance(value, str):
        return f'"{value}"'
    return str(value)
