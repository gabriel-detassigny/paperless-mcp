"""End-to-end tests: a real MCP client (in-memory transport), Paperless mocked by respx.

The MCP client is opened inside each test rather than in a fixture: anyio task
groups must be entered and exited in the same task, and pytest-asyncio runs
async-fixture setup and teardown in different tasks.
"""

import json
from pathlib import Path
from typing import Any

import httpx
import pytest
import respx
from mcp.client import Client
from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ResourceError
from mcp.shared.exceptions import MCPError
from mcp_types import INTERNAL_ERROR, CallToolResult, TextContent, TextResourceContents

from paperless_mcp import __version__
from paperless_mcp.config import Settings
from paperless_mcp.server import OVERVIEW_URI, SERVER_NAME, AppState, create_server, main
from tests.conftest import TOKEN, document, page, tag

READ_ONLY_TOOLS = {
    "list_tags",
    "list_correspondents",
    "list_document_types",
    "search_documents",
    "get_document_content",
    "get_upload_status",
}
WRITE_TOOLS = {"upload_document", "update_document", "create_label", "rename_label", "delete_label"}
# (destructive, idempotent) hints of each tool that changes data.
WRITE_HINTS = {
    "upload_document": (False, False),
    "create_label": (False, False),
    "update_document": (True, True),
    "rename_label": (True, True),
    "delete_label": (True, True),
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

    assert set(tools) == {*READ_ONLY_TOOLS, *WRITE_TOOLS}
    for tool in tools.values():
        assert tool.description
        assert "ctx" not in tool.input_schema["properties"]  # Context must not leak to the LLM
        assert tool.annotations is not None
        assert tool.annotations.read_only_hint is (tool.name in READ_ONLY_TOOLS)
        assert tool.output_schema is not None
    for name, hints in WRITE_HINTS.items():
        annotations = tools[name].annotations
        assert annotations is not None
        assert (annotations.destructive_hint, annotations.idempotent_hint) == hints, name
    assert tools["get_document_content"].input_schema["required"] == ["document_id"]


# --------------------------------------------------------------------------- resources


def mock_metadata(paperless_api: respx.MockRouter) -> None:
    paperless_api.get("/api/tags/", name="tags").respond(json=page([tag(1, "Tax", 3)]))
    paperless_api.get("/api/correspondents/").respond(json=page([tag(2, "ACME", 5)]))
    paperless_api.get("/api/document_types/").respond(json=page([tag(3, "Invoice", 8)]))


async def test_overview_resource_is_listed(server: Server) -> None:
    async with Client(server) as mcp:
        [resource] = (await mcp.list_resources()).resources
        templates = (await mcp.list_resource_templates()).resource_templates

    assert str(resource.uri) == OVERVIEW_URI
    assert resource.mime_type == "application/json"
    assert resource.description
    assert templates == []


async def test_read_overview_resource(server: Server, paperless_api: respx.MockRouter) -> None:
    mock_metadata(paperless_api)

    async with Client(server) as mcp:
        result = await mcp.read_resource(OVERVIEW_URI)

    [contents] = result.contents
    assert isinstance(contents, TextResourceContents)
    assert contents.mime_type == "application/json"
    assert json.loads(contents.text) == {
        "tags": [{"id": 1, "name": "Tax", "document_count": 3, "parent": None}],
        "correspondents": [
            {"id": 2, "name": "ACME", "document_count": 5, "last_correspondence": None}
        ],
        "document_types": [{"id": 3, "name": "Invoice", "document_count": 8}],
    }


async def test_overview_resource_carries_cache_hint(
    server: Server, paperless_api: respx.MockRouter
) -> None:
    mock_metadata(paperless_api)

    async with Client(server) as mcp:
        assert mcp.protocol_version == "2026-07-28"  # cache hints are a 2026-07-28 feature
        result = await mcp.read_resource(OVERVIEW_URI)

    assert result.ttl_ms == 60_000
    assert result.cache_scope == "private"  # depends on what the token may see


async def test_overview_resource_error_reaches_client(
    server: Server, paperless_api: respx.MockRouter
) -> None:
    paperless_api.get("/api/tags/").respond(status_code=401)
    paperless_api.get("/api/correspondents/").respond(json=page([]))
    paperless_api.get("/api/document_types/").respond(json=page([]))

    async with Client(server) as mcp:
        with pytest.raises(MCPError) as caught:
            await mcp.read_resource(OVERVIEW_URI)

    assert caught.value.code == INTERNAL_ERROR
    assert "check PAPERLESS_TOKEN" in caught.value.message
    assert TOKEN not in caught.value.message


async def test_overview_resource_outside_lifespan(server: Server) -> None:
    with pytest.raises(ResourceError, match="not running"):
        await server.read_resource(OVERVIEW_URI)


# --------------------------------------------------------------------------- happy paths


async def test_list_tags(server: Server, paperless_api: respx.MockRouter) -> None:
    paperless_api.get("/api/tags/").respond(json=page([tag(1, "Invoice", 4)]))

    result = await call(server, "list_tags", {})

    assert structured(result) == {
        "result": [{"id": 1, "name": "Invoice", "document_count": 4, "parent": None}]
    }


async def test_search_documents(server: Server, paperless_api: respx.MockRouter) -> None:
    hit = {
        "score": 0.5,
        "highlights": "Cloud <b>hosting</b> &amp; support,\n  November",
        "note_highlights": None,
        "rank": 0,
    }
    mock_metadata(paperless_api)
    route = paperless_api.get("/api/documents/").respond(
        json=page(
            [document(7, correspondent=2, document_type=3, tags=[1], __search_hit__=hit)],
            count=3,
            next_page=2,
        )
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
    assert doc["match"] == {"score": 0.5, "snippet": "Cloud hosting & support, November"}
    assert "content" not in doc
    # IDs come with names, so the model needs no lookup calls to read the result.
    assert doc["correspondent"] == {"id": 2, "name": "ACME"}
    assert doc["document_type"] == {"id": 3, "name": "Invoice"}
    assert doc["tags"] == [{"id": 1, "name": "Tax"}]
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
    mock_metadata(paperless_api)
    paperless_api.get("/api/documents/7/").respond(
        json=document(7, content="0123456789" * 30, correspondent=2, tags=[1])
    )

    data = structured(await call(server, "get_document_content", {"document_id": 7, **arguments}))

    assert data["content"] == expected_content
    assert data["truncated"] is truncated
    assert data["total_chars"] == 300
    assert data["document"]["id"] == 7
    assert data["document"]["correspondent"] == {"id": 2, "name": "ACME"}
    assert "content" not in data["document"]  # text appears once, not twice


async def test_metadata_is_fetched_once_per_session(
    server: Server, paperless_api: respx.MockRouter
) -> None:
    mock_metadata(paperless_api)
    paperless_api.get("/api/documents/").respond(json=page([document(7, tags=[1])]))

    async with Client(server) as mcp:
        for _ in range(3):
            await mcp.call_tool("search_documents", {})
        await mcp.read_resource(OVERVIEW_URI)

    assert paperless_api.routes["tags"].call_count == 1  # cached across calls and the resource


async def test_search_survives_metadata_failure(
    server: Server, paperless_api: respx.MockRouter
) -> None:
    paperless_api.get("/api/tags/").respond(status_code=403)
    paperless_api.get("/api/correspondents/").respond(json=page([]))
    paperless_api.get("/api/document_types/").respond(json=page([]))
    paperless_api.get("/api/documents/").respond(json=page([document(7, tags=[1])]))

    data = structured(await call(server, "search_documents", {}))

    [doc] = data["documents"]
    assert doc["tags"] == [{"id": 1, "name": None}]  # results without names beat no results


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
        main([])

    assert exc_info.value.code == 2
    captured = capsys.readouterr()
    assert captured.out == ""  # stdout must stay clean: it is the JSON-RPC channel
    assert "invalid configuration" in captured.err


# --------------------------------------------------------------------------- updates


async def test_update_document(server: Server, paperless_api: respx.MockRouter) -> None:
    mock_metadata(paperless_api)
    paperless_api.get("/api/documents/7/").respond(
        json=document(7, title="Scan 0042", correspondent=None, document_type=None, tags=[])
    )
    patch = paperless_api.patch("/api/documents/7/").respond(
        json=document(7, title="Hosting invoice", correspondent=2, document_type=None, tags=[1])
    )

    result = await call(
        server,
        "update_document",
        {"document_id": 7, "title": "Hosting invoice", "correspondent_id": 2, "add_tag_ids": [1]},
    )

    data = structured(result)
    assert json.loads(patch.calls.last.request.content) == {
        "title": "Hosting invoice",
        "correspondent": 2,
        "tags": [1],
    }
    assert data["changes"] == [
        'title: "Scan 0042" -> "Hosting invoice"',
        "correspondent: none -> ACME (2)",
        "tags: +Tax (1)",
    ]
    assert data["document"]["tags"] == [{"id": 1, "name": "Tax"}]


async def test_update_reports_what_paperless_stored(
    server: Server, paperless_api: respx.MockRouter
) -> None:
    mock_metadata(paperless_api)
    paperless_api.get("/api/documents/7/").respond(json=document(7, correspondent=None, tags=[]))
    # Paperless v3 also assigns a tag's parent tags: report the result, not the request.
    paperless_api.patch("/api/documents/7/").respond(
        json=document(7, correspondent=None, tags=[1, 5])
    )

    data = structured(await call(server, "update_document", {"document_id": 7, "add_tag_ids": [1]}))

    assert data["changes"] == ["tags: +Tax (1), +#5"]


async def test_update_that_changes_nothing_skips_the_write(
    server: Server, paperless_api: respx.MockRouter
) -> None:
    mock_metadata(paperless_api)
    paperless_api.get("/api/documents/7/").respond(json=document(7, title="Same", tags=[1]))
    patch = paperless_api.patch("/api/documents/7/")

    data = structured(
        await call(
            server, "update_document", {"document_id": 7, "title": "Same", "add_tag_ids": [1]}
        )
    )

    assert data["changes"] == []
    assert not patch.called


async def test_update_with_unknown_ids_never_reaches_paperless(
    server: Server, paperless_api: respx.MockRouter
) -> None:
    mock_metadata(paperless_api)
    document_routes = paperless_api.route(path__startswith="/api/documents/")

    result = await call(
        server, "update_document", {"document_id": 7, "add_tag_ids": [1, 99], "correspondent_id": 8}
    )

    assert error_text(result).endswith(
        "Unknown tag 99, correspondent 8. Look IDs up with the list_* tools; nothing was changed."
    )
    assert not document_routes.called


@pytest.mark.parametrize(
    ("arguments", "message"),
    [
        ({}, "No changes requested."),
        ({"add_tag_ids": [1], "remove_tag_ids": [1]}, "Tag IDs [1] are in both"),
        ({"correspondent_id": 2, "clear": ["correspondent"]}, "correspondent is both set"),
    ],
)
async def test_update_rejects_invalid_requests(
    server: Server, paperless_api: respx.MockRouter, arguments: dict[str, Any], message: str
) -> None:
    document_routes = paperless_api.route(path__startswith="/api/documents/")

    result = await call(server, "update_document", {"document_id": 7, **arguments})

    assert message in error_text(result)
    assert "pydantic" not in error_text(result)  # no validator URLs in what the model reads
    assert not document_routes.called


# --------------------------------------------------------------------------- labels


async def test_create_label(server: Server, paperless_api: respx.MockRouter) -> None:
    paperless_api.get("/api/correspondents/").respond(json=page([tag(2, "ACME Corp")]))
    create = paperless_api.post("/api/correspondents/").respond(
        status_code=201, json=tag(8, "ACME")
    )

    data = structured(
        await call(server, "create_label", {"kind": "correspondent", "name": "  ACME "})
    )

    assert json.loads(create.calls.last.request.content)["name"] == "ACME"
    assert data == {
        "kind": "correspondent",
        "id": 8,
        "name": "ACME",
        "parent_tag_id": None,
        "change": 'created correspondent "ACME" (ID 8)',
    }


async def test_create_label_refuses_a_case_variant_of_an_existing_name(
    server: Server, paperless_api: respx.MockRouter
) -> None:
    paperless_api.get("/api/tags/").respond(json=page([tag(4, "Invoices")]))
    create = paperless_api.post("/api/tags/")

    result = await call(server, "create_label", {"kind": "tag", "name": "invoices"})

    assert error_text(result).endswith(
        'Tag "Invoices" already exists with ID 4; nothing was changed.'
    )
    assert not create.called


@pytest.mark.parametrize(
    ("arguments", "message"),
    [
        ({"kind": "tag", "name": "   "}, "The name must not be blank."),
        (
            {"kind": "correspondent", "name": "ACME", "parent_tag_id": 1},
            "parent_tag_id only applies to tags; nothing was created.",
        ),
        (
            {"kind": "tag", "name": "Child", "parent_tag_id": 99},
            "Unknown tag 99. Look it up with list_tags; nothing was created.",
        ),
    ],
)
async def test_create_label_rejects_invalid_requests(
    server: Server, paperless_api: respx.MockRouter, arguments: dict[str, Any], message: str
) -> None:
    mock_metadata(paperless_api)
    creates = paperless_api.route(method="POST")

    result = await call(server, "create_label", arguments)

    assert error_text(result).endswith(message)
    assert not creates.called


async def test_created_label_is_named_in_the_same_session(
    server: Server, paperless_api: respx.MockRouter
) -> None:
    mock_metadata(paperless_api)
    before, after = page([tag(1, "Tax")]), page([tag(1, "Tax"), tag(9, "Hosting")])
    # Metadata fetch, then the duplicate check, then the fetch after creation.
    paperless_api.routes["tags"].side_effect = [
        httpx.Response(200, json=body) for body in (before, before, after)
    ]
    paperless_api.post("/api/tags/").respond(status_code=201, json=tag(9, "Hosting"))
    paperless_api.get("/api/documents/7/").respond(json=document(7, tags=[9]))

    async with Client(server) as mcp:
        await mcp.call_tool("get_document_content", {"document_id": 7})  # caches metadata
        structured(await mcp.call_tool("create_label", {"kind": "tag", "name": "Hosting"}))
        result = await mcp.call_tool("get_document_content", {"document_id": 7})

    assert structured(result)["document"]["tags"] == [{"id": 9, "name": "Hosting"}]


async def test_rename_label(server: Server, paperless_api: respx.MockRouter) -> None:
    paperless_api.get("/api/tags/4/").respond(json=tag(4, "invoices"))
    paperless_api.get("/api/tags/").respond(json=page([tag(4, "invoices")]))
    rename = paperless_api.patch("/api/tags/4/").respond(json=tag(4, "Invoices"))

    data = structured(
        await call(server, "rename_label", {"kind": "tag", "label_id": 4, "name": "Invoices"})
    )

    assert rename.called  # a case-only rename is not a clash with itself
    assert data["change"] == 'renamed tag: "invoices" -> "Invoices" (ID 4)'


async def test_rename_to_the_current_name_skips_the_write(
    server: Server, paperless_api: respx.MockRouter
) -> None:
    paperless_api.get("/api/tags/4/").respond(json=tag(4, "Invoices"))
    rename = paperless_api.patch("/api/tags/4/")

    data = structured(
        await call(server, "rename_label", {"kind": "tag", "label_id": 4, "name": "Invoices"})
    )

    assert data["change"] == 'unchanged: the tag is already named "Invoices" (ID 4)'
    assert not rename.called


async def test_rename_refuses_a_name_taken_by_another_label(
    server: Server, paperless_api: respx.MockRouter
) -> None:
    paperless_api.get("/api/document_types/3/").respond(json=tag(3, "Bill"))
    paperless_api.get("/api/document_types/").respond(json=page([tag(5, "Invoice")]))
    rename = paperless_api.patch("/api/document_types/3/")

    result = await call(
        server, "rename_label", {"kind": "document_type", "label_id": 3, "name": "INVOICE"}
    )

    assert 'Document type "Invoice" already exists with ID 5' in error_text(result)
    assert not rename.called


async def test_delete_unused_label(server: Server, paperless_api: respx.MockRouter) -> None:
    paperless_api.get("/api/tags/6/").respond(
        json={**tag(6, "Old", 0), "parent": 2, "children": []}
    )
    delete = paperless_api.delete("/api/tags/6/").respond(status_code=204)

    data = structured(await call(server, "delete_label", {"kind": "tag", "label_id": 6}))

    assert delete.called
    assert data == {
        "kind": "tag",
        "id": 6,
        "name": "Old",
        "parent_tag_id": 2,
        "change": 'deleted tag "Old" (ID 6)',
    }


@pytest.mark.parametrize(
    ("kind", "body", "message"),
    [
        (
            "correspondent",
            tag(6, "ACME", 1),
            'Correspondent "ACME" (6) is used by 1 document. '
            "Remove it from them with update_document first; nothing was deleted.",
        ),
        ("tag", {**tag(6, "Inbox"), "is_inbox_tag": True}, 'Tag "Inbox" (6) is an inbox tag'),
        (
            "tag",
            {**tag(6, "Work"), "children": [tag(7, "Clients")]},
            'Tag "Work" (6) has 1 child tag(s), which Paperless would delete with it.',
        ),
    ],
)
async def test_delete_refuses_labels_that_are_not_safe_to_delete(
    server: Server,
    paperless_api: respx.MockRouter,
    kind: str,
    body: dict[str, Any],
    message: str,
) -> None:
    path = "/api/tags/6/" if kind == "tag" else "/api/correspondents/6/"
    paperless_api.get(path).respond(json=body)
    delete = paperless_api.delete(path)

    result = await call(server, "delete_label", {"kind": kind, "label_id": 6})

    assert message in error_text(result)
    assert error_text(result).endswith("nothing was deleted.")
    assert not delete.called
