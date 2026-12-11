"""End-to-end tests: a real MCP client (in-memory transport), Paperless mocked by respx.

The MCP client is opened inside each test rather than in a fixture: anyio task
groups must be entered and exited in the same task, and pytest-asyncio runs
async-fixture setup and teardown in different tasks.
"""

from pathlib import Path
from typing import Any

import pytest
import respx
from mcp.client import Client
from mcp.server.mcpserver import MCPServer
from mcp_types import CallToolResult, TextContent

from paperless_mcp import __version__
from paperless_mcp.config import Settings
from paperless_mcp.server import SERVER_NAME, AppState, create_server, main
from tests.conftest import TOKEN, document, page, tag

READ_ONLY_TOOLS = {
    "list_tags",
    "list_correspondents",
    "search_documents",
    "get_document_content",
    "get_upload_status",
}
TASK_ID = "1f2e3d4c-0000-4000-8000-000000000000"

type Server = MCPServer[AppState]


@pytest.fixture
def server(settings: Settings) -> Server:
    return create_server(settings)


async def call(server: Server, tool: str, arguments: dict[str, Any]) -> CallToolResult:
    """Open an MCP session, call one tool, close the session."""
    async with Client(server) as mcp:
        return await mcp.call_tool(tool, arguments)


def error_text(result: CallToolResult) -> str:
    assert result.is_error
    [content] = result.content
    assert isinstance(content, TextContent)
    return content.text


def structured(result: CallToolResult) -> dict[str, Any]:
    assert not result.is_error, result.content
    assert result.structured_content is not None
    return dict(result.structured_content)


# --------------------------------------------------------------------------- discovery


async def test_handshake_and_tool_listing(server: Server) -> None:
    async with Client(server) as mcp:
        assert mcp.server_info is not None
        assert mcp.server_info.name == SERVER_NAME
        assert mcp.server_info.version == __version__
        tools = {tool.name: tool for tool in (await mcp.list_tools()).tools}

    assert set(tools) == {*READ_ONLY_TOOLS, "upload_document"}
    for tool in tools.values():
        assert tool.description
        assert "ctx" not in tool.input_schema["properties"]  # Context must not leak to the LLM
        assert tool.annotations is not None
        assert tool.annotations.read_only_hint is (tool.name in READ_ONLY_TOOLS)
        assert tool.output_schema is not None
    upload = tools["upload_document"].annotations
    assert upload is not None
    assert upload.destructive_hint is False
    assert tools["get_document_content"].input_schema["required"] == ["document_id"]


# --------------------------------------------------------------------------- happy paths


async def test_list_tags(server: Server, paperless_api: respx.MockRouter) -> None:
    paperless_api.get("/api/tags/").respond(json=page([tag(1, "Invoice", 4)]))

    result = await call(server, "list_tags", {})

    assert structured(result) == {"result": [{"id": 1, "name": "Invoice", "document_count": 4}]}


async def test_search_documents(server: Server, paperless_api: respx.MockRouter) -> None:
    hit = {"score": 0.5, "highlights": "...", "rank": 0}
    route = paperless_api.get("/api/documents/").respond(
        json=page([document(7, __search_hit__=hit)], count=3, next_page=2)
    )

    result = await call(
        server,
        "search_documents",
        {"query": "hosting", "tag_ids": [1], "created_from": "2026-07-01", "page_size": 1},
    )

    data = structured(result)
    assert data["total"] == 3
    assert data["has_more"] is True
    [doc] = data["documents"]
    assert doc["id"] == 7
    assert doc["search_hit"]["rank"] == 0
    assert "content" not in doc
    params = route.calls.last.request.url.params
    assert params["created__gte"] == "2026-07-01"
    assert params["tags__id__all"] == "1"


@pytest.mark.parametrize(
    ("arguments", "expected_content", "truncated"),
    [
        ({}, "0123456789" * 30, False),
        ({"max_chars": 100}, "0123456789" * 10, True),
        ({"offset": 250, "max_chars": 100}, "0123456789" * 5, False),
    ],
)
async def test_get_document_content_windows_text(
    server: Server,
    paperless_api: respx.MockRouter,
    arguments: dict[str, int],
    expected_content: str,
    truncated: bool,
) -> None:
    paperless_api.get("/api/documents/7/").respond(json=document(7, content="0123456789" * 30))

    data = structured(await call(server, "get_document_content", {"document_id": 7, **arguments}))

    assert data["content"] == expected_content
    assert data["truncated"] is truncated
    assert data["total_chars"] == 300
    assert data["document"]["id"] == 7
    assert "content" not in data["document"]  # text appears once, not twice


# --------------------------------------------------------------------------- errors


async def test_paperless_errors_reach_the_model(
    server: Server, paperless_api: respx.MockRouter
) -> None:
    paperless_api.get("/api/tags/").respond(401, json={"detail": "Invalid token."})

    text = error_text(await call(server, "list_tags", {}))

    assert "check PAPERLESS_TOKEN" in text
    assert TOKEN not in text


async def test_not_found(server: Server, paperless_api: respx.MockRouter) -> None:
    paperless_api.get("/api/documents/99/").respond(404, json={"detail": "Not found."})

    result = await call(server, "get_document_content", {"document_id": 99})

    assert "Document 99 not found" in error_text(result)


async def test_offset_beyond_end(server: Server, paperless_api: respx.MockRouter) -> None:
    paperless_api.get("/api/documents/7/").respond(json=document(7, content="short"))

    result = await call(server, "get_document_content", {"document_id": 7, "offset": 50})

    assert "beyond the end" in error_text(result)


@pytest.mark.parametrize(
    ("tool", "arguments"),
    [
        ("search_documents", {"page_size": 500}),
        ("search_documents", {"created_from": "last tuesday"}),
        ("get_document_content", {"document_id": 0}),
        ("get_document_content", {}),
    ],
)
@pytest.mark.usefixtures("paperless_api")  # any HTTP call would hit an unmocked route
async def test_invalid_arguments_are_rejected(
    server: Server, tool: str, arguments: dict[str, Any]
) -> None:
    result = await call(server, tool, arguments)

    assert result.is_error


# --------------------------------------------------------------------------- uploads


@pytest.fixture
def inbox(tmp_path: Path) -> Path:
    directory = tmp_path / "inbox"
    directory.mkdir()
    return directory.resolve()


@pytest.fixture
def upload_server(settings: Settings, inbox: Path) -> Server:
    return create_server(settings.model_copy(update={"allowed_upload_dir": inbox}))


async def test_instructions_name_the_upload_dir(upload_server: Server, inbox: Path) -> None:
    async with Client(upload_server) as mcp:
        assert mcp.instructions is not None
        assert f"it must be inside {inbox}" in mcp.instructions


async def test_upload_document(
    upload_server: Server, inbox: Path, paperless_api: respx.MockRouter
) -> None:
    (inbox / "invoice.pdf").write_bytes(b"%PDF-1.7 fake")
    route = paperless_api.post("/api/documents/post_document/").respond(json=TASK_ID)

    result = await call(
        upload_server,
        "upload_document",
        {"file_path": str(inbox / "invoice.pdf"), "title": "ACME", "tag_ids": [1, 2]},
    )

    assert structured(result) == {
        "task_id": TASK_ID,
        "file_name": "invoice.pdf",
        "size_bytes": 13,
        "mime_type": "application/pdf",
    }
    assert b'name="title"\r\n\r\nACME' in route.calls.last.request.content


@pytest.mark.usefixtures("paperless_api")  # an upload attempt would hit an unmocked route
async def test_upload_outside_allowed_dir_never_reaches_paperless(
    upload_server: Server, tmp_path: Path
) -> None:
    secret = tmp_path / "secret.pdf"
    secret.write_bytes(b"%PDF-1.7 fake")

    result = await call(upload_server, "upload_document", {"file_path": str(secret)})

    assert "outside the allowed upload directory" in error_text(result)


def task_payload(status: str, related_document: int | None, result: str | None) -> dict[str, Any]:
    return {
        "task_id": TASK_ID,
        "task_file_name": "invoice.pdf",
        "status": status,
        "result": result,
        "related_document": related_document,
        "date_done": None,
    }


@pytest.mark.parametrize(
    ("payload", "expected"),
    [
        (
            task_payload("STARTED", None, None),
            {"status": "STARTED", "done": False, "document_id": None, "message": None},
        ),
        (
            task_payload("SUCCESS", 42, "Success. New document id 42 created"),
            {
                "status": "SUCCESS",
                "done": True,
                "document_id": 42,
                "message": "Success. New document id 42 created",
            },
        ),
        (
            task_payload("FAILURE", None, "Not consuming: It is a duplicate of document #7"),
            {
                "status": "FAILURE",
                "done": True,
                "document_id": None,
                "message": "Not consuming: It is a duplicate of document #7",
            },
        ),
    ],
)
async def test_get_upload_status(
    server: Server,
    paperless_api: respx.MockRouter,
    payload: dict[str, Any],
    expected: dict[str, Any],
) -> None:
    paperless_api.get("/api/tasks/", params={"task_id": TASK_ID}).respond(json=[payload])

    result = await call(server, "get_upload_status", {"task_id": TASK_ID})

    assert structured(result) == {"task_id": TASK_ID, **expected}


@pytest.mark.usefixtures("paperless_api")
async def test_get_upload_status_rejects_non_uuid(server: Server) -> None:
    result = await call(server, "get_upload_status", {"task_id": "../../admin"})

    assert result.is_error


# --------------------------------------------------------------------------- entry point


def test_main_exits_cleanly_on_invalid_config(capsys: pytest.CaptureFixture[str]) -> None:
    with pytest.raises(SystemExit) as exc_info:
        main()

    assert exc_info.value.code == 2
    captured = capsys.readouterr()
    assert captured.out == ""  # stdout must stay clean: it is the JSON-RPC channel
    assert "invalid configuration" in captured.err
