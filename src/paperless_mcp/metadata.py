"""Short-lived cache of Paperless metadata, used to put names on the IDs in documents.

Paperless returns a document's tags, correspondent and document type as bare IDs.
Tool results resolve them to ``{id, name}`` so the model can read a result without
extra lookup calls; this cache keeps that from costing three API requests per tool call.
"""

import logging
import time
from collections.abc import Callable, Collection, Sequence
from dataclasses import dataclass

import anyio

from paperless_mcp.client import PaperlessClient, PaperlessError
from paperless_mcp.models import (
    DocumentInfo,
    DocumentSummary,
    MetadataOverview,
    Ref,
    SearchMatch,
)

logger = logging.getLogger(__name__)

DEFAULT_TTL = 60.0
"""Seconds a fetched overview is reused before the next read fetches a new one."""

MISS_REFRESH_AFTER = 5.0
"""An unknown ID refreshes the cache only if it is at least this old (seconds).

A document can reference a tag this token cannot list, which would otherwise
trigger a refetch on every call.
"""


@dataclass(frozen=True, slots=True)
class _Snapshot:
    overview: MetadataOverview
    fetched_at: float
    tags: dict[int, str]
    correspondents: dict[int, str]
    document_types: dict[int, str]

    @classmethod
    def of(cls, overview: MetadataOverview, fetched_at: float) -> "_Snapshot":
        return cls(
            overview=overview,
            fetched_at=fetched_at,
            tags={t.id: t.name for t in overview.tags},
            correspondents={c.id: c.name for c in overview.correspondents},
            document_types={d.id: d.name for d in overview.document_types},
        )

    def missing(
        self,
        tags: Collection[int],
        correspondents: Collection[int],
        document_types: Collection[int],
    ) -> list[str]:
        return (
            [f"tag {i}" for i in tags if i not in self.tags]
            + [f"correspondent {i}" for i in correspondents if i not in self.correspondents]
            + [f"document type {i}" for i in document_types if i not in self.document_types]
        )

    def knows(self, document: DocumentSummary) -> bool:
        return not self.missing(
            document.tags,
            [document.correspondent] if document.correspondent is not None else [],
            [document.document_type] if document.document_type is not None else [],
        )


class MetadataCache:
    """Tags, correspondents and document types, fetched at most once per ``ttl`` seconds."""

    def __init__(
        self,
        client: PaperlessClient,
        *,
        ttl: float = DEFAULT_TTL,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._client = client
        self._ttl = ttl
        self._clock = clock
        self._lock = anyio.Lock()
        self._snapshot: _Snapshot | None = None

    async def overview(self) -> MetadataOverview:
        """The cached overview, fetched if missing or older than the TTL.

        Raises:
            PaperlessError: if Paperless cannot be queried.
        """
        return (await self._fresh(self._ttl)).overview

    async def describe(self, documents: Sequence[DocumentSummary]) -> list[DocumentInfo]:
        """Documents with names attached to their tag, correspondent and type IDs.

        Never fails on account of metadata: if it cannot be fetched, names are ``None``.
        """
        try:
            snapshot = await self._fresh(self._ttl)
            if not all(snapshot.knows(document) for document in documents):
                # Probably created since the last fetch.
                snapshot = await self._fresh(MISS_REFRESH_AFTER)
        except PaperlessError as exc:
            logger.warning("Could not fetch Paperless metadata for names: %s", exc)
            snapshot = None
        return [_describe(document, snapshot) for document in documents]

    async def unknown_ids(
        self,
        *,
        tags: Collection[int] = (),
        correspondents: Collection[int] = (),
        document_types: Collection[int] = (),
    ) -> list[str]:
        """Problems with IDs that do not exist (or are not visible), e.g. ``"tag 99"``.

        Lets a write be refused with a clear message before it reaches Paperless. If
        metadata cannot be fetched, returns no problems and leaves validation to Paperless.
        """
        try:
            snapshot = await self._fresh(self._ttl)
            if snapshot.missing(tags, correspondents, document_types):
                snapshot = await self._fresh(MISS_REFRESH_AFTER)
        except PaperlessError as exc:
            logger.warning("Could not fetch Paperless metadata to check IDs: %s", exc)
            return []
        return snapshot.missing(tags, correspondents, document_types)

    def invalidate(self) -> None:
        """Forget the cached overview; call after creating, renaming or deleting a label.

        The next read fetches again, so a label created by one tool call is known
        (and named) in the next one instead of up to ``ttl`` seconds later.
        """
        self._snapshot = None

    async def _fresh(self, max_age: float) -> _Snapshot:
        # The lock makes concurrent callers wait for one fetch instead of each starting one.
        async with self._lock:
            snapshot = self._snapshot
            if snapshot is None or self._clock() - snapshot.fetched_at >= max_age:
                overview = await self._client.metadata_overview()
                snapshot = self._snapshot = _Snapshot.of(overview, self._clock())
            return snapshot


def _describe(document: DocumentSummary, snapshot: _Snapshot | None) -> DocumentInfo:
    def ref(names: dict[int, str] | None, item_id: int) -> Ref:
        return Ref(id=item_id, name=names.get(item_id) if names is not None else None)

    tags = snapshot.tags if snapshot else None
    correspondents = snapshot.correspondents if snapshot else None
    document_types = snapshot.document_types if snapshot else None
    return DocumentInfo(
        id=document.id,
        title=document.title,
        created=document.created,
        correspondent=(
            ref(correspondents, document.correspondent)
            if document.correspondent is not None
            else None
        ),
        document_type=(
            ref(document_types, document.document_type)
            if document.document_type is not None
            else None
        ),
        tags=[ref(tags, tag) for tag in document.tags],
        archive_serial_number=document.archive_serial_number,
        original_file_name=document.original_file_name,
        page_count=document.page_count,
        match=SearchMatch.from_hit(document.search_hit) if document.search_hit else None,
    )
