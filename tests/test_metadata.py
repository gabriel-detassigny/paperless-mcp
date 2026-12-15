"""MetadataCache: TTL reuse, refresh on unknown IDs, single-flight fetches, degradation."""

from collections.abc import AsyncIterator
from dataclasses import dataclass
from typing import Any

import anyio
import pytest
import respx

from paperless_mcp.client import PaperlessAuthError, PaperlessClient
from paperless_mcp.config import Settings
from paperless_mcp.metadata import DEFAULT_TTL, MISS_REFRESH_AFTER, MetadataCache
from paperless_mcp.models import Document, DocumentSummary, Ref
from tests.conftest import document, page, tag


@dataclass
class FakeClock:
    """Stands in for time.monotonic so tests move time forward explicitly."""

    now: float = 1000.0

    def __call__(self) -> float:
        return self.now


@pytest.fixture
async def client(settings: Settings) -> AsyncIterator[PaperlessClient]:
    async with PaperlessClient.from_settings(settings) as paperless:
        yield paperless


@pytest.fixture
def clock() -> FakeClock:
    return FakeClock()


@pytest.fixture
def cache(client: PaperlessClient, clock: FakeClock) -> MetadataCache:
    return MetadataCache(client, clock=clock)


@pytest.fixture
def tags_route(paperless_api: respx.MockRouter) -> respx.Route:
    """Mocks the three metadata endpoints; returns the tags route to count fetches."""
    paperless_api.get("/api/correspondents/").respond(json=page([tag(2, "ACME")]))
    paperless_api.get("/api/document_types/").respond(json=page([tag(3, "Invoice")]))
    return paperless_api.get("/api/tags/").respond(json=page([tag(1, "Tax")]))


def doc(**fields: Any) -> DocumentSummary:
    return Document.model_validate(document(7, **fields))


async def test_describe_resolves_names(cache: MetadataCache, tags_route: respx.Route) -> None:
    [info] = await cache.describe([doc(correspondent=2, document_type=3, tags=[1])])

    assert info.correspondent == Ref(id=2, name="ACME")
    assert info.document_type == Ref(id=3, name="Invoice")
    assert info.tags == [Ref(id=1, name="Tax")]
    assert info.title == "Invoice"


async def test_describe_keeps_absent_references_absent(
    cache: MetadataCache, tags_route: respx.Route
) -> None:
    [info] = await cache.describe([doc(correspondent=None, document_type=None, tags=[])])

    assert (info.correspondent, info.document_type, info.tags) == (None, None, [])


async def test_reuses_overview_within_ttl(
    cache: MetadataCache, clock: FakeClock, tags_route: respx.Route
) -> None:
    await cache.overview()
    clock.now += DEFAULT_TTL - 1
    await cache.overview()

    assert tags_route.call_count == 1


async def test_invalidate_forces_the_next_read_to_fetch(
    cache: MetadataCache, tags_route: respx.Route
) -> None:
    await cache.overview()
    cache.invalidate()
    await cache.overview()

    assert tags_route.call_count == 2


async def test_refetches_after_ttl(
    cache: MetadataCache, clock: FakeClock, tags_route: respx.Route
) -> None:
    await cache.overview()
    clock.now += DEFAULT_TTL
    await cache.overview()

    assert tags_route.call_count == 2


async def test_unknown_id_refreshes_a_stale_enough_snapshot(
    cache: MetadataCache, clock: FakeClock, paperless_api: respx.MockRouter
) -> None:
    paperless_api.get("/api/correspondents/").respond(json=page([]))
    paperless_api.get("/api/document_types/").respond(json=page([]))
    tags_route = paperless_api.get("/api/tags/")
    tags_route.side_effect = [
        respx.MockResponse(json=page([tag(1, "Tax")])),
        respx.MockResponse(json=page([tag(1, "Tax"), tag(9, "Brand new")])),
    ]
    await cache.overview()
    clock.now += MISS_REFRESH_AFTER

    [info] = await cache.describe([doc(correspondent=None, tags=[1, 9])])

    assert info.tags == [Ref(id=1, name="Tax"), Ref(id=9, name="Brand new")]
    assert tags_route.call_count == 2


async def test_unknown_id_does_not_refetch_a_recent_snapshot(
    cache: MetadataCache, clock: FakeClock, tags_route: respx.Route
) -> None:
    await cache.overview()
    clock.now += MISS_REFRESH_AFTER - 1

    [info] = await cache.describe([doc(correspondent=None, tags=[1, 404])])

    # A tag this token cannot see must not cause a refetch on every call.
    assert info.tags == [Ref(id=1, name="Tax"), Ref(id=404, name=None)]
    assert tags_route.call_count == 1


async def test_concurrent_callers_share_one_fetch(
    cache: MetadataCache, tags_route: respx.Route
) -> None:
    async with anyio.create_task_group() as group:
        for _ in range(5):
            group.start_soon(cache.overview)

    assert tags_route.call_count == 1


async def test_overview_raises_paperless_errors(
    cache: MetadataCache, paperless_api: respx.MockRouter
) -> None:
    paperless_api.get("/api/tags/").respond(status_code=401)
    paperless_api.get("/api/correspondents/").respond(json=page([]))
    paperless_api.get("/api/document_types/").respond(json=page([]))

    with pytest.raises(PaperlessAuthError):
        await cache.overview()


async def test_describe_degrades_without_caching_the_failure(
    cache: MetadataCache, paperless_api: respx.MockRouter
) -> None:
    paperless_api.get("/api/correspondents/").respond(json=page([tag(2, "ACME")]))
    paperless_api.get("/api/document_types/").respond(json=page([]))
    tags_route = paperless_api.get("/api/tags/")
    tags_route.side_effect = [
        respx.MockResponse(status_code=503),
        respx.MockResponse(json=page([tag(1, "Tax")])),
    ]

    [degraded] = await cache.describe([doc(correspondent=2, tags=[1])])
    [recovered] = await cache.describe([doc(correspondent=2, tags=[1])])

    assert degraded.tags == [Ref(id=1, name=None)]
    assert degraded.correspondent == Ref(id=2, name=None)
    assert recovered.tags == [Ref(id=1, name="Tax")]


async def test_unknown_ids(cache: MetadataCache, tags_route: respx.Route) -> None:
    problems = await cache.unknown_ids(tags=[1, 99], correspondents=[2], document_types=[42])

    assert problems == ["tag 99", "document type 42"]


async def test_unknown_ids_refresh_once_for_new_ids(
    cache: MetadataCache, clock: FakeClock, paperless_api: respx.MockRouter
) -> None:
    paperless_api.get("/api/correspondents/").respond(json=page([]))
    paperless_api.get("/api/document_types/").respond(json=page([]))
    tags_route = paperless_api.get("/api/tags/")
    tags_route.side_effect = [
        respx.MockResponse(json=page([])),
        respx.MockResponse(json=page([tag(9, "Created a moment ago")])),
    ]
    await cache.overview()
    clock.now += MISS_REFRESH_AFTER

    assert await cache.unknown_ids(tags=[9]) == []
    assert tags_route.call_count == 2


async def test_unknown_ids_defer_to_paperless_when_metadata_fails(
    cache: MetadataCache, paperless_api: respx.MockRouter
) -> None:
    paperless_api.get("/api/tags/").respond(status_code=500)
    paperless_api.get("/api/correspondents/").respond(json=page([]))
    paperless_api.get("/api/document_types/").respond(json=page([]))

    assert await cache.unknown_ids(tags=[1]) == []
