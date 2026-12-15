"""Async HTTP client for the Paperless-ngx REST API.

Knows nothing about MCP: it speaks HTTP, returns domain models from
``models.py`` and raises ``PaperlessError`` subclasses with messages that are
safe to show to an LLM (they never contain the API token).
"""

from types import TracebackType
from typing import Any, Self

import anyio
import httpx
from pydantic import BaseModel, TypeAdapter, ValidationError

from paperless_mcp import __version__
from paperless_mcp.config import Settings
from paperless_mcp.models import (
    LABEL_NOUNS,
    Correspondent,
    Document,
    DocumentQuery,
    DocumentType,
    DocumentUpload,
    LabelDetail,
    LabelKind,
    MetadataOverview,
    Page,
    Tag,
    Task,
)
from paperless_mcp.uploads import UploadFile

API_VERSION = 9
"""Pinned Paperless REST API version.

v9 is served by Paperless-ngx 2.16+ and 3.x, and its tag/correspondent/document
shapes match v10 for every field this client reads. Moving to v10 changes the
tasks endpoint (paginated, renamed fields): update ``get_task`` with it.
"""

_LIST_PAGE_SIZE = 100
_LABEL_PATHS: dict[LabelKind, str] = {
    "tag": "api/tags/",
    "correspondent": "api/correspondents/",
    "document_type": "api/document_types/",
}
_MATCH_NONE = 0
"""Paperless matching algorithm "None": the label is never assigned automatically."""
_MAX_DETAIL_CHARS = 300
_ENDPOINT_NOT_FOUND = "Paperless-ngx API endpoint not found: check PAPERLESS_URL."


class PaperlessError(Exception):
    """Base class for all errors raised by ``PaperlessClient``."""


class PaperlessConnectionError(PaperlessError):
    """Paperless could not be reached (DNS, refused connection, timeout, TLS...)."""


class PaperlessResponseError(PaperlessError):
    """Paperless answered with an unexpected HTTP status or an unparseable body."""

    def __init__(self, message: str, status_code: int | None = None) -> None:
        super().__init__(message)
        self.status_code = status_code


class PaperlessAuthError(PaperlessResponseError):
    """401/403: the token is invalid or lacks permission."""


class PaperlessNotFoundError(PaperlessResponseError):
    """404: the requested object does not exist (or is not visible to this token)."""


class PaperlessClient:
    """Thin, typed wrapper around the Paperless-ngx REST API.

    Takes an already configured ``httpx.AsyncClient`` (dependency injection);
    use :meth:`from_settings` to build one with auth and version headers.
    Use as an async context manager so the connection pool is closed.
    """

    def __init__(self, http: httpx.AsyncClient) -> None:
        self._http = http

    @classmethod
    def from_settings(cls, settings: Settings) -> Self:
        http = httpx.AsyncClient(
            base_url=str(settings.url),
            headers={
                "Authorization": f"Token {settings.token.get_secret_value()}",
                "Accept": f"application/json; version={API_VERSION}",
                "User-Agent": f"paperless-mcp/{__version__}",
            },
            timeout=settings.timeout,
        )
        return cls(http)

    async def __aenter__(self) -> Self:
        return self

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        await self.aclose()

    async def aclose(self) -> None:
        await self._http.aclose()

    # ----------------------------------------------------------------------- endpoints

    async def list_tags(self, name_contains: str | None = None) -> list[Tag]:
        """All tags visible to the token, optionally filtered by a name substring."""
        return await self._list_all("api/tags/", Tag, _name_filter(name_contains))

    async def list_correspondents(self, name_contains: str | None = None) -> list[Correspondent]:
        """All correspondents visible to the token, optionally filtered by a name substring."""
        # Paperless only computes last_correspondence (a per-row MAX aggregate) when asked;
        # without this flag the field is silently null.
        params = {**_name_filter(name_contains), "last_correspondence": "true"}
        return await self._list_all("api/correspondents/", Correspondent, params)

    async def list_document_types(self, name_contains: str | None = None) -> list[DocumentType]:
        """All document types visible to the token, optionally filtered by a name substring."""
        return await self._list_all(
            "api/document_types/", DocumentType, _name_filter(name_contains)
        )

    async def list_labels(
        self, kind: LabelKind, name_contains: str | None = None
    ) -> list[Tag] | list[Correspondent] | list[DocumentType]:
        """All labels of one kind, optionally filtered by a name substring."""
        if kind == "tag":
            return await self.list_tags(name_contains)
        if kind == "correspondent":
            return await self.list_correspondents(name_contains)
        return await self.list_document_types(name_contains)

    async def get_label(self, kind: LabelKind, label_id: int) -> LabelDetail:
        """One tag, correspondent or document type, with a fresh document count."""
        data = await self._request_json(
            "GET", f"{_LABEL_PATHS[kind]}{label_id}/", not_found=_label_not_found(kind, label_id)
        )
        return _parse(LabelDetail, data)

    async def create_label(
        self, kind: LabelKind, name: str, parent_tag_id: int | None = None
    ) -> LabelDetail:
        """Create a label that Paperless never assigns automatically (matching "None").

        Paperless' own default ("Any word" with an empty pattern) matches nothing either,
        but sending "None" explicitly makes the intent visible in its UI.
        """
        body: dict[str, Any] = {"name": name, "matching_algorithm": _MATCH_NONE}
        if parent_tag_id is not None:
            body["parent"] = parent_tag_id
        data = await self._request_json("POST", _LABEL_PATHS[kind], json=body)
        return _parse(LabelDetail, data)

    async def rename_label(self, kind: LabelKind, label_id: int, name: str) -> LabelDetail:
        """Rename a label; every document using it shows the new name."""
        data = await self._request_json(
            "PATCH",
            f"{_LABEL_PATHS[kind]}{label_id}/",
            not_found=_label_not_found(kind, label_id),
            json={"name": name},
        )
        return _parse(LabelDetail, data)

    async def delete_label(self, kind: LabelKind, label_id: int) -> None:
        """Delete a label. Paperless removes it from every document and deletes child tags."""
        await self._request(
            "DELETE", f"{_LABEL_PATHS[kind]}{label_id}/", not_found=_label_not_found(kind, label_id)
        )

    async def metadata_overview(self) -> MetadataOverview:
        """Tags, correspondents and document types, fetched concurrently.

        Uses an anyio task group, the SDK's own concurrency layer, rather than
        ``asyncio.TaskGroup``: on Python 3.12 a failing ``asyncio.TaskGroup`` child
        cancels the parent task in a way that leaks out of the SDK's anyio cancel scopes.
        """
        tags: list[Tag] = []
        correspondents: list[Correspondent] = []
        document_types: list[DocumentType] = []

        async def fetch_tags() -> None:
            tags.extend(await self.list_tags())

        async def fetch_correspondents() -> None:
            correspondents.extend(await self.list_correspondents())

        async def fetch_document_types() -> None:
            document_types.extend(await self.list_document_types())

        try:
            async with anyio.create_task_group() as group:
                group.start_soon(fetch_tags)
                group.start_soon(fetch_correspondents)
                group.start_soon(fetch_document_types)
        except* PaperlessError as failures:
            # The group cancels the sibling requests; surface the first failure as-is.
            raise failures.exceptions[0] from None
        return MetadataOverview(
            tags=tags, correspondents=correspondents, document_types=document_types
        )

    async def search_documents(self, query: DocumentQuery) -> Page[Document]:
        """One page of documents matching ``query``, without OCR text."""
        data = await self._request_json("GET", "api/documents/", params=query.to_params())
        return _parse(Page[Document], data)

    async def get_document(self, document_id: int) -> Document:
        """A single document including its full OCR text."""
        data = await self._request_json(
            "GET", f"api/documents/{document_id}/", not_found=f"Document {document_id} not found."
        )
        return _parse(Document, data)

    async def update_document(self, document_id: int, patch: dict[str, Any]) -> Document:
        """Apply a partial update and return the document as Paperless stored it.

        ``patch`` uses Paperless field names; ``tags``, if present, replaces the whole list.
        """
        data = await self._request_json(
            "PATCH",
            f"api/documents/{document_id}/",
            not_found=f"Document {document_id} not found.",
            json=patch,
        )
        return _parse(Document, data)

    async def upload_document(self, file: UploadFile, metadata: DocumentUpload) -> str:
        """Upload a validated local file; returns the consumption task's UUID.

        The file is streamed as ``multipart/form-data``, never loaded whole
        into memory. Paperless processes it asynchronously: poll ``get_task``.
        """
        with file.path.open("rb") as handle:
            data = await self._request_json(
                "POST",
                "api/documents/post_document/",
                data=metadata.to_form_data(),
                files={"document": (file.path.name, handle, file.mime_type)},
            )
        if not isinstance(data, str) or not data:
            raise PaperlessResponseError("Paperless-ngx did not return a task ID for the upload.")
        return data

    async def get_task(self, task_id: str) -> Task:
        """Status of a background task, such as the consumption of an upload."""
        data = await self._request_json("GET", "api/tasks/", params={"task_id": task_id})
        tasks = _parse(_TASK_LIST, data)
        if not tasks:
            raise PaperlessNotFoundError(
                f"No task {task_id} found. It may not be registered yet: retry in a few seconds."
            )
        return tasks[0]

    # ----------------------------------------------------------------------- plumbing

    async def _list_all[M: BaseModel](
        self, path: str, model: type[M], params: dict[str, str | int]
    ) -> list[M]:
        """Fetch every page of a list endpoint.

        Paginates by page number rather than following the absolute ``next``
        URL, which can point at the wrong scheme/host behind a reverse proxy.
        """
        items: list[M] = []
        page_number = 1
        while True:
            data = await self._request_json(
                "GET", path, params={**params, "page": page_number, "page_size": _LIST_PAGE_SIZE}
            )
            page = _parse(Page[model], data)  # type: ignore[valid-type]
            items.extend(page.results)
            if page.next is None or not page.results:
                return items
            page_number += 1

    async def _request_json(
        self,
        method: str,
        path: str,
        *,
        not_found: str = _ENDPOINT_NOT_FOUND,
        **kwargs: Any,
    ) -> Any:
        """Send a request (see :meth:`_request`) and decode its JSON body."""
        response = await self._request(method, path, not_found=not_found, **kwargs)
        try:
            return response.json()
        except ValueError as exc:
            raise PaperlessResponseError(
                "Paperless-ngx returned a non-JSON response.", response.status_code
            ) from exc

    async def _request(
        self,
        method: str,
        path: str,
        *,
        not_found: str = _ENDPOINT_NOT_FOUND,
        **kwargs: Any,
    ) -> httpx.Response:
        """Send a request; map transport failures and error statuses to PaperlessErrors."""
        try:
            response = await self._http.request(method, path, **kwargs)
        except httpx.TimeoutException as exc:
            raise PaperlessConnectionError("Timed out waiting for Paperless-ngx.") from exc
        except httpx.TransportError as exc:
            raise PaperlessConnectionError(
                f"Could not connect to Paperless-ngx: {type(exc).__name__}."
            ) from exc

        _raise_for_status(response, not_found)
        return response


_TASK_LIST = TypeAdapter(list[Task])


def _label_not_found(kind: LabelKind, label_id: int) -> str:
    return f"{LABEL_NOUNS[kind].capitalize()} {label_id} not found."


def _name_filter(name_contains: str | None) -> dict[str, str | int]:
    return {"name__icontains": name_contains} if name_contains else {}


def _parse[M](model: type[M] | TypeAdapter[M], data: Any) -> M:
    adapter = model if isinstance(model, TypeAdapter) else TypeAdapter(model)
    try:
        return adapter.validate_python(data)
    except ValidationError as exc:
        raise PaperlessResponseError(
            f"Unexpected response shape from Paperless-ngx ({exc.error_count()} validation errors)."
        ) from exc


def _raise_for_status(response: httpx.Response, not_found: str) -> None:
    status = response.status_code
    if response.is_success:
        return
    detail = _error_detail(response)
    suffix = f" Server said: {detail}" if detail else ""
    if status == httpx.codes.UNAUTHORIZED:
        raise PaperlessAuthError(
            "Authentication with Paperless-ngx failed: check PAPERLESS_TOKEN." + suffix, status
        )
    if status == httpx.codes.FORBIDDEN:
        raise PaperlessAuthError(
            "The Paperless-ngx token lacks permission for this action." + suffix, status
        )
    if status == httpx.codes.NOT_FOUND:
        raise PaperlessNotFoundError(not_found, status)
    if status == httpx.codes.NOT_ACCEPTABLE:
        raise PaperlessResponseError(
            f"This Paperless-ngx server does not support API version {API_VERSION}"
            " (requires Paperless-ngx 2.16 or newer)." + suffix,
            status,
        )
    if status >= httpx.codes.INTERNAL_SERVER_ERROR:
        raise PaperlessResponseError(f"Paperless-ngx server error (HTTP {status}).", status)
    raise PaperlessResponseError(
        f"Paperless-ngx rejected the request (HTTP {status}).{suffix}", status
    )


def _error_detail(response: httpx.Response) -> str:
    """Extract DRF's ``{"detail": ...}`` (or a field-error dict) for the error message."""
    try:
        body = response.json()
    except ValueError:
        return ""
    if isinstance(body, dict) and isinstance(body.get("detail"), str):
        text = str(body["detail"])
    elif isinstance(body, dict | list):
        text = str(body)
    else:
        return ""
    return text[:_MAX_DETAIL_CHARS]
