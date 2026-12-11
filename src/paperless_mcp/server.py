"""MCP transport layer: builds the ``MCPServer`` and registers tools.

Business logic lives in ``client.py`` (Paperless HTTP API) and ``models.py``
(domain types); this module only adapts them to the MCP protocol: argument
schemas, descriptions the LLM reads, and error translation.
"""

import sys
from collections.abc import AsyncIterator, Iterator
from contextlib import asynccontextmanager, contextmanager
from datetime import date
from typing import Annotated, Any

from mcp.server.mcpserver import Context, MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from mcp_types import ToolAnnotations
from pydantic import Field, ValidationError

from paperless_mcp import __version__
from paperless_mcp.client import PaperlessClient, PaperlessError
from paperless_mcp.config import Settings
from paperless_mcp.models import (
    Correspondent,
    DocumentContent,
    DocumentQuery,
    DocumentSearchResult,
    Tag,
)

SERVER_NAME = "paperless-mcp"

INSTRUCTIONS = """\
Tools for a Paperless-ngx document archive.
- Tags, correspondents and document types are referenced by integer ID. Call list_tags and \
list_correspondents to map names to IDs before filtering; never guess IDs.
- search_documents returns compact summaries without document text. Use get_document_content \
to read a document's OCR text (paginate long documents with offset)."""

READ_ONLY = ToolAnnotations(read_only_hint=True, open_world_hint=False)

# A plain alias, not a PEP 695 `type` statement: the SDK detects Context params by annotation
# and does not unwrap TypeAliasType, so `ctx` would leak into the tool input schema.
PaperlessContext = Context[PaperlessClient, Any]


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
    page: Annotated[int, Field(ge=1, description="1-based page number.")] = 1,
    page_size: Annotated[int, Field(ge=1, le=100, description="Results per page.")] = 25,
) -> DocumentSearchResult:
    """Search and filter documents. Returns summaries (no OCR text), newest first unless a
    full-text query ranks them by relevance."""
    criteria = DocumentQuery(
        query=query,
        tag_ids=tag_ids or [],
        correspondent_id=correspondent_id,
        document_type_id=document_type_id,
        created_from=created_from,
        created_to=created_to,
        page=page,
        page_size=page_size,
    )
    with _tool_errors():
        result = await _client(ctx).search_documents(criteria)
    return DocumentSearchResult(
        total=result.count,
        page=page,
        page_size=page_size,
        has_more=result.next is not None,
        documents=list(result.results),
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
    with _tool_errors():
        document = await _client(ctx).get_document(document_id)

    total = len(document.content)
    if offset > total:
        raise ToolError(f"offset {offset} is beyond the end of the text ({total} characters).")
    window = document.content[offset : offset + max_chars]
    return DocumentContent(
        document=document,
        content=window,
        offset=offset,
        total_chars=total,
        truncated=offset + len(window) < total,
    )


# --------------------------------------------------------------------------- wiring


def _client(ctx: PaperlessContext) -> PaperlessClient:
    """The PaperlessClient opened by the server lifespan."""
    return ctx.request_context.lifespan_context


@contextmanager
def _tool_errors() -> Iterator[None]:
    """Turn anticipated Paperless failures into ToolErrors the model can read and act on."""
    try:
        yield
    except PaperlessError as exc:
        raise ToolError(str(exc)) from exc


def create_server(settings: Settings) -> MCPServer[PaperlessClient]:
    """Build a configured MCP server.

    The Paperless client is created in the server *lifespan*: opened once when
    a transport session starts, closed on shutdown, and shared by every tool.
    """

    @asynccontextmanager
    async def lifespan(_: MCPServer[PaperlessClient]) -> AsyncIterator[PaperlessClient]:
        async with PaperlessClient.from_settings(settings) as client:
            yield client

    server: MCPServer[PaperlessClient] = MCPServer(
        name=SERVER_NAME,
        version=__version__,
        instructions=INSTRUCTIONS,
        lifespan=lifespan,
    )
    for tool in (list_tags, list_correspondents, search_documents, get_document_content):
        server.add_tool(tool, annotations=READ_ONLY)
    return server


def main() -> None:
    """Console-script entry point: validate config, then serve over stdio."""
    try:
        settings = Settings()
    except ValidationError as exc:
        # stdout is the JSON-RPC channel on stdio transport: diagnostics go to stderr.
        print(f"paperless-mcp: invalid configuration\n{exc}", file=sys.stderr)
        raise SystemExit(2) from exc

    create_server(settings).run(transport="stdio")
