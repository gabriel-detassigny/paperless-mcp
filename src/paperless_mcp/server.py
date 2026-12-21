"""MCP transport layer: builds the ``MCPServer`` and registers tools and resources.

Business logic lives in ``client.py`` (Paperless HTTP API) and ``models.py``
(domain types); this module only adapts them to the MCP protocol: argument
schemas, descriptions the LLM reads, and error translation.
"""

import argparse
import sys
from collections.abc import AsyncIterator, Awaitable, Callable, Iterator, Sequence
from contextlib import asynccontextmanager, contextmanager
from dataclasses import dataclass
from datetime import date
from typing import Annotated, Any, NoReturn
from uuid import UUID

from mcp.server.caching import CacheHint
from mcp.server.mcpserver import Context, MCPServer
from mcp.server.mcpserver.exceptions import ResourceError, ToolError
from mcp_types import Annotations, ToolAnnotations
from pydantic import Field, ValidationError

from paperless_mcp import __version__
from paperless_mcp.client import PaperlessClient, PaperlessError
from paperless_mcp.config import HttpSettings, Settings
from paperless_mcp.http_transport import (
    DEFAULT_HOST,
    DEFAULT_PORT,
    ConfigurationError,
    HttpOptions,
)
from paperless_mcp.http_transport import serve as serve_http
from paperless_mcp.metadata import DEFAULT_TTL, MetadataCache
from paperless_mcp.models import (
    LABEL_NOUNS,
    MAX_LABEL_NAME,
    ClearableField,
    Correspondent,
    DocumentChanges,
    DocumentContent,
    DocumentQuery,
    DocumentSearchResult,
    DocumentType,
    DocumentUpdate,
    DocumentUpload,
    LabelChange,
    LabelDetail,
    LabelKind,
    SortOrder,
    Tag,
    UploadAccepted,
    UploadStatus,
    describe_changes,
)
from paperless_mcp.uploads import SUPPORTED_TYPES, UploadValidationError, validate_upload

SERVER_NAME = "paperless-mcp"

INSTRUCTIONS = """\
Tools for a Paperless-ngx document archive.
- Tags, correspondents and document types are referenced by integer ID. Call list_tags, \
list_correspondents and list_document_types to map names to IDs before filtering; never guess \
IDs. If the {overview_uri} resource is in context, use its IDs instead.
- search_documents returns compact summaries without document text. Use get_document_content \
to read a document's OCR text (paginate long documents with offset).
{upload_line}\
- update_document edits metadata only (title, correspondent, type, date, ASN, tags), never the \
text or file. Tags are added or removed, never replaced wholesale. Report its `changes` to the \
user; they contain the previous values needed to undo.
- create_label, rename_label and delete_label manage tags, correspondents and document types. \
Before creating one, check the list_* tools for an existing label with a similar name. \
delete_label only deletes labels that no document uses."""

UPLOAD_INSTRUCTIONS = """\
- upload_document takes an absolute local file path ({upload_rule}). Paperless processes \
uploads in the background: poll get_upload_status with the returned task_id until done is \
true, then use the document_id it reports.
"""

READ_ONLY = ToolAnnotations(read_only_hint=True, open_world_hint=False)
CREATES = ToolAnnotations(
    read_only_hint=False, destructive_hint=False, idempotent_hint=False, open_world_hint=False
)
UPDATES = ToolAnnotations(
    read_only_hint=False, destructive_hint=True, idempotent_hint=True, open_world_hint=False
)
DELETES = ToolAnnotations(
    read_only_hint=False, destructive_hint=True, idempotent_hint=True, open_world_hint=False
)
_FINISHED_STATUSES = frozenset({"SUCCESS", "FAILURE", "REVOKED"})

OVERVIEW_URI = "paperless://metadata/overview"
# Metadata changes rarely, so clients on the 2026-07-28 protocol may reuse a read for a minute.
# "private": the content depends on what the Paperless token is allowed to see.
RESOURCE_CACHE = CacheHint(ttl_ms=int(DEFAULT_TTL * 1000), scope="private")


@dataclass(frozen=True, slots=True)
class AppState:
    """Per-server state created by the lifespan and shared by all tools."""

    client: PaperlessClient
    settings: Settings
    metadata: MetadataCache


# A plain alias, not a PEP 695 `type` statement: the SDK detects Context params by annotation
# and does not unwrap TypeAliasType, so `ctx` would leak into the tool input schema.
PaperlessContext = Context[AppState, Any]


# --------------------------------------------------------------------------- tools


async def list_tags(
    ctx: PaperlessContext,
    name_contains: Annotated[
        str | None, Field(description="Case-insensitive substring to filter tag names.")
    ] = None,
) -> list[Tag]:
    """List tags in the Paperless archive with their IDs and document counts."""
    with _tool_errors():
        return await _client(ctx).list_tags(name_contains)


async def list_correspondents(
    ctx: PaperlessContext,
    name_contains: Annotated[
        str | None, Field(description="Case-insensitive substring to filter correspondent names.")
    ] = None,
) -> list[Correspondent]:
    """List correspondents (senders/issuers of documents) with their IDs and document counts."""
    with _tool_errors():
        return await _client(ctx).list_correspondents(name_contains)


async def list_document_types(
    ctx: PaperlessContext,
    name_contains: Annotated[
        str | None, Field(description="Case-insensitive substring to filter document type names.")
    ] = None,
) -> list[DocumentType]:
    """List document types (e.g. Invoice, Receipt) with their IDs and document counts."""
    with _tool_errors():
        return await _client(ctx).list_document_types(name_contains)


async def search_documents(
    ctx: PaperlessContext,
    query: Annotated[
        str | None,
        Field(
            description=(
                "Full-text query over title, OCR content, tags, correspondent and notes. "
                "Supports quoted phrases and AND/OR/NOT. Omit to filter only."
            )
        ),
    ] = None,
    tag_ids: Annotated[
        list[int] | None, Field(description="Only documents having ALL of these tag IDs.")
    ] = None,
    correspondent_id: Annotated[int | None, Field(description="Correspondent ID.")] = None,
    document_type_id: Annotated[int | None, Field(description="Document type ID.")] = None,
    created_from: Annotated[
        date | None, Field(description="Earliest document date (inclusive), YYYY-MM-DD.")
    ] = None,
    created_to: Annotated[
        date | None, Field(description="Latest document date (inclusive), YYYY-MM-DD.")
    ] = None,
    sort: Annotated[
        SortOrder | None,
        Field(
            description=(
                "Result order by document date. Default: relevance when `query` is set, "
                "otherwise newest. Use newest with a query for 'latest N matching ...'."
            )
        ),
    ] = None,
    page: Annotated[int, Field(ge=1, description="1-based page number.")] = 1,
    page_size: Annotated[int, Field(ge=1, le=100, description="Results per page.")] = 25,
) -> DocumentSearchResult:
    """Search and filter documents. Returns summaries (no OCR text); full-text hits include a
    short snippet around the match."""
    criteria = DocumentQuery(
        query=query,
        tag_ids=tag_ids or [],
        correspondent_id=correspondent_id,
        document_type_id=document_type_id,
        created_from=created_from,
        created_to=created_to,
        sort=sort,
        page=page,
        page_size=page_size,
    )
    state = _state(ctx)
    with _tool_errors():
        result = await state.client.search_documents(criteria)
    return DocumentSearchResult(
        total=result.count,
        page=page,
        page_size=page_size,
        has_more=result.next is not None,
        documents=await state.metadata.describe(result.results),
    )


async def get_document_content(
    ctx: PaperlessContext,
    document_id: Annotated[int, Field(ge=1, description="Document ID.")],
    offset: Annotated[
        int, Field(ge=0, description="Character offset to start reading the OCR text from.")
    ] = 0,
    max_chars: Annotated[
        int, Field(ge=100, le=100_000, description="Maximum characters of OCR text to return.")
    ] = 20_000,
) -> DocumentContent:
    """Get a document's metadata and OCR text. Long text is returned in windows: if
    `truncated` is true, call again with a larger `offset`."""
    state = _state(ctx)
    with _tool_errors():
        document = await state.client.get_document(document_id)

    total = len(document.content)
    if offset > total:
        raise ToolError(f"offset {offset} is beyond the end of the text ({total} characters).")
    window = document.content[offset : offset + max_chars]
    [info] = await state.metadata.describe([document])
    return DocumentContent(
        document=info,
        content=window,
        offset=offset,
        total_chars=total,
        truncated=offset + len(window) < total,
    )


async def upload_document(
    ctx: PaperlessContext,
    file_path: Annotated[
        str,
        Field(description=f"Absolute path of a local {SUPPORTED_TYPES} file to upload."),
    ],
    title: Annotated[
        str | None, Field(description="Document title. Omit to let Paperless decide.")
    ] = None,
    correspondent_id: Annotated[int | None, Field(description="Correspondent ID.")] = None,
    document_type_id: Annotated[int | None, Field(description="Document type ID.")] = None,
    tag_ids: Annotated[list[int] | None, Field(description="Tag IDs to assign.")] = None,
    created: Annotated[
        date | None, Field(description="Document date (e.g. invoice date), YYYY-MM-DD.")
    ] = None,
) -> UploadAccepted:
    """Upload a local PDF or image to Paperless with optional metadata. Processing (OCR,
    matching) happens in the background: follow it with get_upload_status."""
    state = _state(ctx)
    try:
        file = validate_upload(file_path, state.settings.allowed_upload_dir)
    except UploadValidationError as exc:
        raise ToolError(str(exc)) from exc

    metadata = DocumentUpload(
        title=title,
        correspondent_id=correspondent_id,
        document_type_id=document_type_id,
        tag_ids=tag_ids or [],
        created=created,
    )
    with _tool_errors():
        task_id = await state.client.upload_document(file, metadata)
    return UploadAccepted(
        task_id=task_id, file_name=file.path.name, size_bytes=file.size, mime_type=file.mime_type
    )


async def update_document(
    ctx: PaperlessContext,
    document_id: Annotated[int, Field(ge=1, description="Document ID.")],
    title: Annotated[str | None, Field(description="New title.")] = None,
    correspondent_id: Annotated[int | None, Field(description="New correspondent ID.")] = None,
    document_type_id: Annotated[int | None, Field(description="New document type ID.")] = None,
    created: Annotated[date | None, Field(description="New document date, YYYY-MM-DD.")] = None,
    archive_serial_number: Annotated[
        int | None, Field(description="New archive serial number (must be unique).")
    ] = None,
    add_tag_ids: Annotated[
        list[int] | None, Field(description="Tag IDs to add; existing tags are kept.")
    ] = None,
    remove_tag_ids: Annotated[list[int] | None, Field(description="Tag IDs to remove.")] = None,
    clear: Annotated[
        list[ClearableField] | None,
        Field(description="Fields to unset (an omitted argument means 'leave unchanged')."),
    ] = None,
) -> DocumentUpdate:
    """Change a document's metadata. Only the fields you pass change; returns the updated
    document and a before -> after list of what changed."""
    try:
        changes = DocumentChanges(
            title=title,
            correspondent_id=correspondent_id,
            document_type_id=document_type_id,
            created=created,
            archive_serial_number=archive_serial_number,
            add_tag_ids=add_tag_ids or [],
            remove_tag_ids=remove_tag_ids or [],
            clear=clear or [],
        )
    except ValidationError as exc:
        raise ToolError(_validation_message(exc)) from exc

    state = _state(ctx)
    if unknown := await state.metadata.unknown_ids(
        tags=changes.add_tag_ids,
        correspondents=[correspondent_id] if correspondent_id else [],
        document_types=[document_type_id] if document_type_id else [],
    ):
        raise ToolError(
            f"Unknown {', '.join(unknown)}. Look IDs up with the list_* tools; nothing was changed."
        )

    with _tool_errors():
        current = await state.client.get_document(document_id)
        patch = changes.patch_for(current)
        updated = await state.client.update_document(document_id, patch) if patch else current
    before, after = await state.metadata.describe([current, updated])
    return DocumentUpdate(document=after, changes=describe_changes(before, after))


LabelKindArg = Annotated[
    LabelKind, Field(description="Kind of label: tag, correspondent or document_type.")
]
LabelIdArg = Annotated[int, Field(ge=1, description="ID of the tag, correspondent or type.")]


async def create_label(
    ctx: PaperlessContext,
    kind: LabelKindArg,
    name: Annotated[
        str, Field(min_length=1, max_length=MAX_LABEL_NAME, description="Name of the new label.")
    ],
    parent_tag_id: Annotated[
        int | None, Field(ge=1, description="Parent tag ID, to nest a new tag. Tags only.")
    ] = None,
) -> LabelChange:
    """Create a tag, correspondent or document type. Refused if one of that kind already has
    the name (ignoring case). Paperless never assigns it automatically: apply it to documents
    with update_document."""
    state = _state(ctx)
    name = _label_name(name)
    if parent_tag_id is not None:
        if kind != "tag":
            raise ToolError("parent_tag_id only applies to tags; nothing was created.")
        if unknown := await state.metadata.unknown_ids(tags=[parent_tag_id]):
            raise ToolError(
                f"Unknown {unknown[0]}. Look it up with list_tags; nothing was created."
            )

    with _tool_errors():
        await _refuse_duplicate(state.client, kind, name)
        created = await state.client.create_label(kind, name, parent_tag_id)
    state.metadata.invalidate()
    return _label_change(kind, created, f'created {LABEL_NOUNS[kind]} "{created.name}"')


async def rename_label(
    ctx: PaperlessContext,
    kind: LabelKindArg,
    label_id: LabelIdArg,
    name: Annotated[
        str, Field(min_length=1, max_length=MAX_LABEL_NAME, description="The new name.")
    ],
) -> LabelChange:
    """Rename a tag, correspondent or document type, everywhere it is used. Refused if another
    one of that kind already has the name (ignoring case)."""
    state = _state(ctx)
    name = _label_name(name)
    noun = LABEL_NOUNS[kind]
    with _tool_errors():
        current = await state.client.get_label(kind, label_id)
        if current.name == name:
            return _label_change(kind, current, f'unchanged: the {noun} is already named "{name}"')
        await _refuse_duplicate(state.client, kind, name, except_id=label_id)
        renamed = await state.client.rename_label(kind, label_id, name)
    state.metadata.invalidate()
    return _label_change(kind, renamed, f'renamed {noun}: "{current.name}" -> "{renamed.name}"')


async def delete_label(
    ctx: PaperlessContext,
    kind: LabelKindArg,
    label_id: LabelIdArg,
) -> LabelChange:
    """Delete a tag, correspondent or document type that no document uses. Refused for labels
    still in use, inbox tags and tags with child tags. Deleted labels cannot be restored, only
    recreated under a new ID."""
    state = _state(ctx)
    with _tool_errors():
        current = await state.client.get_label(kind, label_id)
        if blocker := _delete_blocker(kind, current):
            raise ToolError(f"{blocker}; nothing was deleted.")
        await state.client.delete_label(kind, label_id)
    state.metadata.invalidate()
    return _label_change(kind, current, f'deleted {LABEL_NOUNS[kind]} "{current.name}"')


async def get_upload_status(
    ctx: PaperlessContext,
    task_id: Annotated[UUID, Field(description="task_id returned by upload_document.")],
) -> UploadStatus:
    """Check whether an uploaded document has been processed and get its document ID."""
    with _tool_errors():
        task = await _client(ctx).get_task(str(task_id))
    return UploadStatus(
        task_id=task.task_id,
        status=task.status,
        done=task.status in _FINISHED_STATUSES,
        document_id=task.related_document,
        message=task.result,
    )


def _label_name(name: str) -> str:
    if not (stripped := name.strip()):
        raise ToolError("The name must not be blank.")
    return stripped


async def _refuse_duplicate(
    client: PaperlessClient, kind: LabelKind, name: str, *, except_id: int | None = None
) -> None:
    """Refuse a name already taken by another label of ``kind``, ignoring case.

    Paperless itself only rejects exact duplicates (per owner), so "Acme" next to "ACME"
    would otherwise be accepted.
    """
    for label in await client.list_labels(kind, name):
        if label.name.casefold() == name.casefold() and label.id != except_id:
            raise ToolError(
                f'{LABEL_NOUNS[kind].capitalize()} "{label.name}" already exists with ID '
                f"{label.id}; nothing was changed."
            )


def _delete_blocker(kind: LabelKind, label: LabelDetail) -> str | None:
    """Why deleting ``label`` is refused, or None if it is safe.

    The document count covers documents this token can see, excluding the trash.
    """
    described = f'{LABEL_NOUNS[kind].capitalize()} "{label.name}" ({label.id})'
    if label.is_inbox_tag:
        return f"{described} is an inbox tag, added to every new document. Unset that in Paperless"
    if label.document_count:
        plural = "s" if label.document_count != 1 else ""
        return (
            f"{described} is used by {label.document_count} document{plural}. "
            "Remove it from them with update_document first"
        )
    if label.children:
        return (
            f"{described} has {len(label.children)} child tag(s), which Paperless would "
            "delete with it. Delete or move them first"
        )
    return None


def _label_change(kind: LabelKind, label: LabelDetail, change: str) -> LabelChange:
    return LabelChange(
        kind=kind,
        id=label.id,
        name=label.name,
        parent_tag_id=label.parent,
        change=f"{change} (ID {label.id})",
    )


# --------------------------------------------------------------------------- resources


@dataclass(slots=True)
class _StateSlot:
    """Holds the lifespan state for handlers the SDK cannot inject a Context into.

    Static resources (fixed URI, no template variables) take no arguments at all, so unlike
    tools they cannot reach ``ctx.request_context.lifespan_context``.
    """

    current: AppState | None = None

    def get(self) -> AppState:
        if self.current is None:
            raise ResourceError("The server is not running.")
        return self.current


def _overview_resource(slot: _StateSlot) -> Callable[[], Awaitable[str]]:
    async def metadata_overview() -> str:
        try:
            overview = await slot.get().metadata.overview()
        except PaperlessError as exc:
            raise ResourceError(str(exc)) from exc
        return overview.model_dump_json()

    return metadata_overview


# --------------------------------------------------------------------------- wiring


def _state(ctx: PaperlessContext) -> AppState:
    """The state opened by the server lifespan."""
    return ctx.request_context.lifespan_context


def _validation_message(exc: ValidationError) -> str:
    """Pydantic's errors as one readable sentence, without its URLs and input echoes."""
    return " ".join(
        str(error["msg"]).removeprefix("Value error, ").rstrip(".") + "." for error in exc.errors()
    )


def _client(ctx: PaperlessContext) -> PaperlessClient:
    return _state(ctx).client


@contextmanager
def _tool_errors() -> Iterator[None]:
    """Turn anticipated Paperless failures into ToolErrors the model can read and act on."""
    try:
        yield
    except PaperlessError as exc:
        raise ToolError(str(exc)) from exc


def create_server(settings: Settings, *, uploads: bool = True) -> MCPServer[AppState]:
    """Build a configured MCP server.

    ``uploads=False`` leaves out upload_document and get_upload_status. Over HTTP the file
    paths they take refer to the server's filesystem, not the user's, so they only make sense
    with a deliberately shared folder.

    The Paperless client is created in the server *lifespan*: opened once when
    the server starts, closed on shutdown, and shared by every tool and resource, as is
    the metadata cache that puts names on the IDs in tool results.
    """
    slot = _StateSlot()

    @asynccontextmanager
    async def lifespan(_: MCPServer[AppState]) -> AsyncIterator[AppState]:
        async with PaperlessClient.from_settings(settings) as client:
            slot.current = AppState(
                client=client, settings=settings, metadata=MetadataCache(client)
            )
            try:
                yield slot.current
            finally:
                slot.current = None

    upload_dir = settings.allowed_upload_dir
    upload_rule = f"it must be inside {upload_dir}" if upload_dir else "PDF or image"
    upload_line = UPLOAD_INSTRUCTIONS.format(upload_rule=upload_rule) if uploads else ""
    server: MCPServer[AppState] = MCPServer(
        name=SERVER_NAME,
        version=__version__,
        instructions=INSTRUCTIONS.format(upload_line=upload_line, overview_uri=OVERVIEW_URI),
        lifespan=lifespan,
        cache_hints={"resources/read": RESOURCE_CACHE},
    )
    for tool in (
        list_tags,
        list_correspondents,
        list_document_types,
        search_documents,
        get_document_content,
    ):
        server.add_tool(tool, annotations=READ_ONLY)
    if uploads:
        server.add_tool(get_upload_status, annotations=READ_ONLY)
        server.add_tool(upload_document, annotations=CREATES)
    server.add_tool(update_document, annotations=UPDATES)
    server.add_tool(create_label, annotations=CREATES)
    server.add_tool(rename_label, annotations=UPDATES)
    server.add_tool(delete_label, annotations=DELETES)

    server.resource(
        OVERVIEW_URI,
        name="metadata_overview",
        title="Paperless metadata overview",
        description=(
            "All tags, correspondents and document types with their IDs and document counts. "
            "Attach it so the model can filter by ID without lookup calls."
        ),
        mime_type="application/json",
        annotations=Annotations(audience=["user", "assistant"]),
    )(_overview_resource(slot))
    return server


def main(argv: Sequence[str] | None = None) -> None:
    """Console-script entry point: parse options, validate config, then serve.

    Diagnostics go to stderr: on stdio transport, stdout is the JSON-RPC channel.
    """
    args = _parse_args(argv)
    try:
        settings = Settings()
        http = HttpSettings() if args.transport == "streamable-http" else None
    except ValidationError as exc:
        _exit(f"invalid configuration\n{_config_errors(exc)}")

    if http is None:
        if settings.allowed_upload_dir is None:
            _warn(
                "PAPERLESS_ALLOWED_UPLOAD_DIR is not set; upload_document accepts PDFs and "
                "images from anywhere this user can read."
            )
        create_server(settings).run(transport="stdio")
        return

    options = HttpOptions(
        host=args.host,
        port=args.port,
        allowed_hosts=tuple(args.allowed_host),
        auth_token=http.auth_token,
    )
    try:
        options.check()
    except ConfigurationError as exc:
        _exit(str(exc))
    uploads = settings.allowed_upload_dir is not None
    if not uploads:
        _warn(
            "upload tools are disabled: over HTTP, file paths refer to this server's "
            "filesystem. Set PAPERLESS_ALLOWED_UPLOAD_DIR to a shared folder to enable them."
        )
    serve_http(create_server(settings, uploads=uploads), options)


def _parse_args(argv: Sequence[str] | None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        prog="paperless-mcp", description="MCP server for Paperless-ngx."
    )
    parser.add_argument(
        "--transport",
        choices=("stdio", "streamable-http"),
        default="stdio",
        help="stdio (default) for a host that starts this process itself; streamable-http to "
        "serve MCP over the network at /mcp.",
    )
    parser.add_argument(
        "--host",
        default=DEFAULT_HOST,
        help=f"HTTP only: address to listen on (default {DEFAULT_HOST}). Any non-loopback "
        "address requires MCP_AUTH_TOKEN.",
    )
    parser.add_argument(
        "--port", type=int, default=DEFAULT_PORT, help=f"HTTP only (default {DEFAULT_PORT})."
    )
    parser.add_argument(
        "--allowed-host",
        action="append",
        default=[],
        metavar="HOST[:PORT]",
        help="HTTP only, repeatable: accept only requests whose Host header matches, e.g. "
        "mcp.example.com or mcp.example.com:* (DNS rebinding protection).",
    )
    return parser.parse_args(argv)


def _config_errors(exc: ValidationError) -> str:
    """One line per invalid setting, without pydantic's input echo (it could be a secret)."""
    return "\n".join(
        f"  {'.'.join(str(part) for part in error['loc']) or exc.title}: {error['msg']}"
        for error in exc.errors()
    )


def _warn(message: str) -> None:
    print(f"paperless-mcp: warning: {message}", file=sys.stderr)


def _exit(message: str) -> NoReturn:
    print(f"paperless-mcp: {message}", file=sys.stderr)
    raise SystemExit(2)
