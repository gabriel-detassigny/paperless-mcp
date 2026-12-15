"""Unit tests for ``PaperlessClient`` against a respx-mocked Paperless API."""

import json
import re
from collections.abc import AsyncIterator
from datetime import date
from email import policy
from email.message import EmailMessage
from email.parser import BytesParser
from pathlib import Path

import httpx
import pytest
import respx

from paperless_mcp.client import (
    API_VERSION,
    PaperlessAuthError,
    PaperlessClient,
    PaperlessConnectionError,
    PaperlessError,
    PaperlessNotFoundError,
    PaperlessResponseError,
)
from paperless_mcp.config import Settings
from paperless_mcp.models import DocumentQuery, DocumentUpload, LabelKind, SortOrder
from paperless_mcp.uploads import validate_upload
from tests.conftest import TOKEN, document, page, tag


@pytest.fixture
async def client(settings: Settings) -> AsyncIterator[PaperlessClient]:
    async with PaperlessClient.from_settings(settings) as paperless:
        yield paperless


# --------------------------------------------------------------------------- headers & URLs


async def test_sends_auth_version_and_user_agent_headers(
    client: PaperlessClient, paperless_api: respx.MockRouter
) -> None:
    route = paperless_api.get("/api/tags/").respond(json=page([]))

    await client.list_tags()

    headers = route.calls.last.request.headers
    assert headers["Authorization"] == f"Token {TOKEN}"
    assert headers["Accept"] == f"application/json; version={API_VERSION}"
    assert headers["User-Agent"].startswith("paperless-mcp/")


async def test_respects_base_url_sub_path() -> None:
    settings = Settings(url="https://example.test/paperless", token="t")  # type: ignore[arg-type]
    with respx.mock() as router:
        route = router.get("https://example.test/paperless/api/tags/").respond(json=page([]))
        async with PaperlessClient.from_settings(settings) as paperless:
            await paperless.list_tags()

    assert route.called


# --------------------------------------------------------------------------- list endpoints


async def test_list_tags_follows_pagination(
    client: PaperlessClient, paperless_api: respx.MockRouter
) -> None:
    route = paperless_api.get("/api/tags/")
    route.side_effect = [
        httpx.Response(200, json=page([tag(1, "Invoice", 4)], count=2, next_page=2)),
        httpx.Response(200, json=page([tag(2, "Receipt")], count=2)),
    ]

    tags = await client.list_tags()

    assert [(t.id, t.name, t.document_count) for t in tags] == [
        (1, "Invoice", 4),
        (2, "Receipt", 0),
    ]
    assert [call.request.url.params["page"] for call in route.calls] == ["1", "2"]
    assert route.calls.last.request.url.params["page_size"] == "100"


async def test_list_tags_empty(client: PaperlessClient, paperless_api: respx.MockRouter) -> None:
    paperless_api.get("/api/tags/").respond(json=page([]))

    assert await client.list_tags() == []


async def test_list_tags_name_filter(
    client: PaperlessClient, paperless_api: respx.MockRouter
) -> None:
    route = paperless_api.get("/api/tags/", params={"name__icontains": "inv"}).respond(
        json=page([tag(1, "Invoice")])
    )

    await client.list_tags("inv")

    assert route.called


async def test_list_correspondents(
    client: PaperlessClient, paperless_api: respx.MockRouter
) -> None:
    route = paperless_api.get("/api/correspondents/").respond(
        json=page(
            [
                {
                    "id": 3,
                    "slug": "acme",
                    "name": "ACME Hosting",
                    "document_count": 12,
                    "last_correspondence": "2026-11-30",
                    "matching_algorithm": 1,
                }
            ]
        )
    )

    [correspondent] = await client.list_correspondents()

    assert correspondent.name == "ACME Hosting"
    assert correspondent.last_correspondence == date(2026, 11, 30)
    # Opt-in on list requests: without it Paperless returns null for every row.
    assert route.calls.last.request.url.params["last_correspondence"] == "true"


async def test_list_document_types(
    client: PaperlessClient, paperless_api: respx.MockRouter
) -> None:
    route = paperless_api.get("/api/document_types/").respond(
        json=page([tag(5, "Invoice", 9)])  # same shape as a tag
    )

    [document_type] = await client.list_document_types("inv")

    assert (document_type.id, document_type.name, document_type.document_count) == (5, "Invoice", 9)
    assert route.calls.last.request.url.params["name__icontains"] == "inv"


async def test_metadata_overview(client: PaperlessClient, paperless_api: respx.MockRouter) -> None:
    paperless_api.get("/api/tags/").respond(json=page([tag(1, "Tax")]))
    paperless_api.get("/api/correspondents/").respond(json=page([tag(2, "ACME")]))
    paperless_api.get("/api/document_types/").respond(json=page([tag(3, "Invoice")]))

    overview = await client.metadata_overview()

    assert [t.name for t in overview.tags] == ["Tax"]
    assert [c.name for c in overview.correspondents] == ["ACME"]
    assert [d.name for d in overview.document_types] == ["Invoice"]


async def test_metadata_overview_surfaces_one_typed_error(
    client: PaperlessClient, paperless_api: respx.MockRouter
) -> None:
    paperless_api.get("/api/tags/").respond(json=page([]))
    paperless_api.get("/api/correspondents/").respond(status_code=403)
    paperless_api.get("/api/document_types/").respond(json=page([]))

    # A bare PaperlessError, not an ExceptionGroup from the TaskGroup.
    with pytest.raises(PaperlessAuthError, match="lacks permission"):
        await client.metadata_overview()


# --------------------------------------------------------------------------- documents


async def test_search_documents_full_text_maps_all_filters(
    client: PaperlessClient, paperless_api: respx.MockRouter
) -> None:
    hit = {"score": 0.9, "highlights": 'cloud <span class="match">hosting</span>', "rank": 0}
    route = paperless_api.get("/api/documents/").respond(
        json=page([document(7, __search_hit__=hit)], count=31, next_page=2)
    )

    result = await client.search_documents(
        DocumentQuery(
            query="hosting",
            tag_ids=[1, 2],
            correspondent_id=3,
            document_type_id=4,
            created_from=date(2026, 7, 1),
            created_to=date(2026, 9, 30),
            page=1,
            page_size=10,
        )
    )

    params = route.calls.last.request.url.params
    assert dict(params) == {
        "page": "1",
        "page_size": "10",
        "fields": (
            "id,title,created,correspondent,document_type,tags,"
            "archive_serial_number,original_file_name,page_count"
        ),
        "query": "hosting",
        "tags__id__all": "1,2",
        "correspondent__id": "3",
        "document_type__id": "4",
        "created__gte": "2026-07-01",
        "created__lte": "2026-09-30",
    }
    assert result.count == 31
    assert result.next is not None
    [doc] = result.results
    assert doc.id == 7
    assert doc.search_hit is not None
    assert doc.search_hit.rank == 0


async def test_search_documents_without_query_orders_newest_first(
    client: PaperlessClient, paperless_api: respx.MockRouter
) -> None:
    route = paperless_api.get("/api/documents/").respond(json=page([]))

    result = await client.search_documents(DocumentQuery(correspondent_id=3))

    params = route.calls.last.request.url.params
    assert params["ordering"] == "-created"
    assert "query" not in params
    assert result.results == []


@pytest.mark.parametrize(
    ("query", "sort", "ordering"),
    [
        ("hosting", None, None),  # relevance: Paperless ranks full-text hits itself
        ("hosting", "relevance", None),
        ("hosting", "newest", "-created"),  # "latest N invoices matching ..."
        ("hosting", "oldest", "created"),
        (None, None, "-created"),
        (None, "relevance", "-created"),  # nothing to rank by: fall back to newest
        (None, "oldest", "created"),
    ],
)
def test_document_query_ordering(
    query: str | None, sort: SortOrder | None, ordering: str | None
) -> None:
    params = DocumentQuery(query=query, sort=sort).to_params()

    assert params.get("ordering") == ordering


async def test_get_document_returns_content(
    client: PaperlessClient, paperless_api: respx.MockRouter
) -> None:
    paperless_api.get("/api/documents/7/").respond(json=document(7, content="VAT 20%: 12.00"))

    doc = await client.get_document(7)

    assert doc.content == "VAT 20%: 12.00"
    assert doc.created == date(2026, 9, 15)
    assert doc.tags == [1, 2]


async def test_update_document_sends_json_patch(
    client: PaperlessClient, paperless_api: respx.MockRouter
) -> None:
    route = paperless_api.patch("/api/documents/7/").respond(
        json=document(7, title="New", tags=[2, 4])
    )

    updated = await client.update_document(7, {"title": "New", "tags": [2, 4]})

    request = route.calls.last.request
    assert request.headers["content-type"] == "application/json"
    assert json.loads(request.content) == {"title": "New", "tags": [2, 4]}
    assert (updated.title, updated.tags) == ("New", [2, 4])


async def test_update_document_field_error_reaches_caller(
    client: PaperlessClient, paperless_api: respx.MockRouter
) -> None:
    paperless_api.patch("/api/documents/7/").respond(
        status_code=400,
        json={
            "archive_serial_number": ["Document with this Archive Serial Number already exists."]
        },
    )

    with pytest.raises(PaperlessResponseError, match="Archive Serial Number already exists"):
        await client.update_document(7, {"archive_serial_number": 12})


async def test_update_document_not_found(
    client: PaperlessClient, paperless_api: respx.MockRouter
) -> None:
    paperless_api.patch("/api/documents/99/").respond(status_code=404)

    with pytest.raises(PaperlessNotFoundError, match="Document 99 not found"):
        await client.update_document(99, {"title": "x"})


# --------------------------------------------------------------------------- labels


@pytest.mark.parametrize(
    ("kind", "path"),
    [
        ("tag", "/api/tags/"),
        ("correspondent", "/api/correspondents/"),
        ("document_type", "/api/document_types/"),
    ],
)
async def test_create_label_never_matches_automatically(
    client: PaperlessClient, paperless_api: respx.MockRouter, kind: LabelKind, path: str
) -> None:
    route = paperless_api.post(path).respond(status_code=201, json=tag(9, "New"))

    created = await client.create_label(kind, "New")

    assert json.loads(route.calls.last.request.content) == {"name": "New", "matching_algorithm": 0}
    assert (created.id, created.name) == (9, "New")


async def test_create_tag_with_parent(
    client: PaperlessClient, paperless_api: respx.MockRouter
) -> None:
    route = paperless_api.post("/api/tags/").respond(
        status_code=201, json={**tag(9, "Child"), "parent": 4, "children": []}
    )

    created = await client.create_label("tag", "Child", parent_tag_id=4)

    assert json.loads(route.calls.last.request.content)["parent"] == 4
    assert created.parent == 4


async def test_rename_label_patches_only_the_name(
    client: PaperlessClient, paperless_api: respx.MockRouter
) -> None:
    route = paperless_api.patch("/api/correspondents/3/").respond(json=tag(3, "ACME Corp"))

    renamed = await client.rename_label("correspondent", 3, "ACME Corp")

    assert json.loads(route.calls.last.request.content) == {"name": "ACME Corp"}
    assert renamed.name == "ACME Corp"


async def test_get_label_reads_tag_details(
    client: PaperlessClient, paperless_api: respx.MockRouter
) -> None:
    paperless_api.get("/api/tags/4/").respond(
        json={**tag(4, "Inbox", 2), "is_inbox_tag": True, "parent": None, "children": [tag(5, "x")]}
    )

    label = await client.get_label("tag", 4)

    assert (label.document_count, label.is_inbox_tag, len(label.children)) == (2, True, 1)


async def test_delete_label_accepts_an_empty_response(
    client: PaperlessClient, paperless_api: respx.MockRouter
) -> None:
    route = paperless_api.delete("/api/document_types/3/").respond(status_code=204)

    await client.delete_label("document_type", 3)

    assert route.called


async def test_missing_label_names_its_kind(
    client: PaperlessClient, paperless_api: respx.MockRouter
) -> None:
    paperless_api.delete("/api/document_types/99/").respond(status_code=404)

    with pytest.raises(PaperlessNotFoundError, match="Document type 99 not found"):
        await client.delete_label("document_type", 99)


# --------------------------------------------------------------------------- errors


@pytest.mark.parametrize(
    ("status", "body", "error_type", "message"),
    [
        (401, {"detail": "Invalid token."}, PaperlessAuthError, "check PAPERLESS_TOKEN"),
        (403, {"detail": "Forbidden"}, PaperlessAuthError, "lacks permission"),
        (
            404,
            {"detail": "No Document matches the given query."},
            PaperlessNotFoundError,
            "Document 7 not found",
        ),
        (
            406,
            {"detail": 'Invalid version in "Accept" header.'},
            PaperlessResponseError,
            "API version",
        ),
        (500, None, PaperlessResponseError, "server error (HTTP 500)"),
        (
            400,
            {"page_size": ["invalid"]},
            PaperlessResponseError,
            "rejected the request (HTTP 400)",
        ),
    ],
)
async def test_http_errors_are_mapped(
    client: PaperlessClient,
    paperless_api: respx.MockRouter,
    status: int,
    body: dict[str, object] | None,
    error_type: type[PaperlessError],
    message: str,
) -> None:
    response = httpx.Response(status, json=body) if body else httpx.Response(status, text="oops")
    paperless_api.get("/api/documents/7/").mock(return_value=response)

    with pytest.raises(error_type, match=re.escape(message)) as exc_info:
        await client.get_document(7)

    assert isinstance(exc_info.value, PaperlessResponseError)
    assert exc_info.value.status_code == status
    assert TOKEN not in str(exc_info.value)


async def test_error_includes_server_detail(
    client: PaperlessClient, paperless_api: respx.MockRouter
) -> None:
    paperless_api.get("/api/tags/").respond(401, json={"detail": "Invalid token."})

    with pytest.raises(PaperlessAuthError, match=r"Server said: Invalid token\."):
        await client.list_tags()


@pytest.mark.parametrize(
    ("exc", "message"),
    [
        (httpx.ConnectError("refused"), "Could not connect to Paperless-ngx: ConnectError"),
        (httpx.ReadTimeout("slow"), "Timed out"),
    ],
)
async def test_transport_errors_are_mapped(
    client: PaperlessClient, paperless_api: respx.MockRouter, exc: Exception, message: str
) -> None:
    paperless_api.get("/api/tags/").mock(side_effect=exc)

    with pytest.raises(PaperlessConnectionError, match=message):
        await client.list_tags()


async def test_non_json_body_raises(
    client: PaperlessClient, paperless_api: respx.MockRouter
) -> None:
    paperless_api.get("/api/tags/").respond(200, text="<html>login</html>")

    with pytest.raises(PaperlessResponseError, match="non-JSON"):
        await client.list_tags()


async def test_unexpected_shape_raises(
    client: PaperlessClient, paperless_api: respx.MockRouter
) -> None:
    paperless_api.get("/api/documents/7/").respond(json={"id": "not-an-int"})

    with pytest.raises(PaperlessResponseError, match="Unexpected response shape"):
        await client.get_document(7)


# --------------------------------------------------------------------------- uploads & tasks


async def test_upload_document_sends_multipart_form(
    client: PaperlessClient, paperless_api: respx.MockRouter, tmp_path: Path
) -> None:
    pdf = tmp_path / "invoice.pdf"
    pdf.write_bytes(b"%PDF-1.7 fake")
    route = paperless_api.post("/api/documents/post_document/").respond(
        json="1f2e3d4c-0000-4000-8000-000000000000"
    )
    metadata = DocumentUpload(
        title="ACME invoice",
        correspondent_id=3,
        document_type_id=4,
        tag_ids=[1, 2],
        created=date(2026, 9, 15),
    )

    task_id = await client.upload_document(validate_upload(pdf, None), metadata)

    assert task_id == "1f2e3d4c-0000-4000-8000-000000000000"
    request = route.calls.last.request
    assert request.headers["Content-Type"].startswith("multipart/form-data; boundary=")
    assert parse_multipart(request) == {
        "title": [("ACME invoice", None, None)],
        "correspondent": [("3", None, None)],
        "document_type": [("4", None, None)],
        "tags": [("1", None, None), ("2", None, None)],
        "created": [("2026-09-15", None, None)],
        "document": [("%PDF-1.7 fake", "invoice.pdf", "application/pdf")],
    }


async def test_upload_document_omits_unset_metadata(
    client: PaperlessClient, paperless_api: respx.MockRouter, tmp_path: Path
) -> None:
    pdf = tmp_path / "scan.pdf"
    pdf.write_bytes(b"%PDF-1.7 fake")
    route = paperless_api.post("/api/documents/post_document/").respond(json="task-uuid")

    await client.upload_document(validate_upload(pdf, None), DocumentUpload())

    assert set(parse_multipart(route.calls.last.request)) == {"document"}


async def test_upload_document_rejected_by_paperless(
    client: PaperlessClient, paperless_api: respx.MockRouter, tmp_path: Path
) -> None:
    pdf = tmp_path / "invoice.pdf"
    pdf.write_bytes(b"%PDF-1.7 fake")
    paperless_api.post("/api/documents/post_document/").respond(
        400, json={"tags": ['Invalid pk "99" - object does not exist.']}
    )

    with pytest.raises(PaperlessResponseError, match=r"HTTP 400.*Invalid pk \"99\""):
        await client.upload_document(validate_upload(pdf, None), DocumentUpload(tag_ids=[99]))


async def test_upload_document_requires_task_id(
    client: PaperlessClient, paperless_api: respx.MockRouter, tmp_path: Path
) -> None:
    pdf = tmp_path / "invoice.pdf"
    pdf.write_bytes(b"%PDF-1.7 fake")
    paperless_api.post("/api/documents/post_document/").respond(json={"unexpected": True})

    with pytest.raises(PaperlessResponseError, match="did not return a task ID"):
        await client.upload_document(validate_upload(pdf, None), DocumentUpload())


async def test_get_task(client: PaperlessClient, paperless_api: respx.MockRouter) -> None:
    route = paperless_api.get("/api/tasks/", params={"task_id": "abc"}).respond(
        json=[
            {
                "id": 12,
                "task_id": "abc",
                "task_name": "consume_file",
                "task_file_name": "invoice.pdf",
                "type": "manual_task",
                "status": "SUCCESS",
                "date_created": "2026-12-11T10:00:00Z",
                "date_done": "2026-12-11T10:00:09Z",
                "result": "Success. New document id 42 created",
                "acknowledged": False,
                "related_document": 42,
                "duplicate_documents": [],
                "owner": 1,
            }
        ]
    )

    task = await client.get_task("abc")

    assert route.called
    assert (task.status, task.related_document) == ("SUCCESS", 42)


async def test_get_task_unknown(client: PaperlessClient, paperless_api: respx.MockRouter) -> None:
    paperless_api.get("/api/tasks/").respond(json=[])

    with pytest.raises(PaperlessNotFoundError, match="No task abc found"):
        await client.get_task("abc")


def parse_multipart(request: httpx.Request) -> dict[str, list[tuple[str, str | None, str | None]]]:
    """Decode a multipart body into {field: [(value, filename, content_type), ...]}."""
    message = BytesParser(policy=policy.HTTP).parsebytes(
        b"Content-Type: " + request.headers["Content-Type"].encode() + b"\r\n\r\n" + request.content
    )
    assert isinstance(message, EmailMessage)
    fields: dict[str, list[tuple[str, str | None, str | None]]] = {}
    for part in message.iter_parts():
        assert isinstance(part, EmailMessage)
        name = part.get_param("name", header="content-disposition")
        assert isinstance(name, str)
        filename = part.get_filename()
        content_type = part.get_content_type() if filename else None
        payload = part.get_payload(decode=True)
        assert isinstance(payload, bytes)
        fields.setdefault(name, []).append((payload.decode(), filename, content_type))
    return fields
