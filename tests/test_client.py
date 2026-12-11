"""Unit tests for ``PaperlessClient`` against a respx-mocked Paperless API."""

import re
from collections.abc import AsyncIterator
from datetime import date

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
from paperless_mcp.models import DocumentQuery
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
    paperless_api.get("/api/correspondents/").respond(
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


async def test_get_document_returns_content(
    client: PaperlessClient, paperless_api: respx.MockRouter
) -> None:
    paperless_api.get("/api/documents/7/").respond(json=document(7, content="VAT 20%: 12.00"))

    doc = await client.get_document(7)

    assert doc.content == "VAT 20%: 12.00"
    assert doc.created == date(2026, 9, 15)
    assert doc.tags == [1, 2]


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
