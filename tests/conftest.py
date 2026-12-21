"""Shared pytest fixtures."""

import os
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
import respx

from paperless_mcp.config import Settings

BASE_URL = "https://paperless.example.test"
TOKEN = "test-token-do-not-leak"


@pytest.fixture(autouse=True)
def isolated_env(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """Keep the developer's real environment and ``.env`` out of every test.

    Removes any ``PAPERLESS_*`` and ``MCP_*`` variables and runs the test from an empty temp
    directory so ``Settings`` cannot pick up a local ``.env`` file.
    """
    for key in list(os.environ):
        if key.startswith(("PAPERLESS_", "MCP_")):
            monkeypatch.delenv(key)
    monkeypatch.chdir(tmp_path)


@pytest.fixture
def base_env(monkeypatch: pytest.MonkeyPatch) -> None:
    """Minimal valid configuration in the environment."""
    monkeypatch.setenv("PAPERLESS_URL", BASE_URL)
    monkeypatch.setenv("PAPERLESS_TOKEN", "test-token")


@pytest.fixture
def settings() -> Settings:
    return Settings(url=BASE_URL, token=TOKEN)  # type: ignore[arg-type]


@pytest.fixture
def paperless_api() -> Iterator[respx.MockRouter]:
    """Intercepts all httpx traffic; any request to an unmocked route fails the test."""
    with respx.mock(base_url=BASE_URL, assert_all_called=False) as router:
        yield router


# --------------------------------------------------------------------------- payload builders


def page(
    results: list[dict[str, Any]], *, count: int | None = None, next_page: int | None = None
) -> dict[str, Any]:
    """A Paperless paginated list response."""
    return {
        "count": len(results) if count is None else count,
        "next": f"{BASE_URL}/api/x/?page={next_page}" if next_page else None,
        "previous": None,
        "results": results,
    }


def tag(tag_id: int, name: str, document_count: int = 0) -> dict[str, Any]:
    return {
        "id": tag_id,
        "slug": name.lower(),
        "name": name,
        "color": "#a6cee3",
        "match": "",
        "matching_algorithm": 6,
        "document_count": document_count,
        "owner": 1,
        "user_can_change": True,
    }


def document(
    doc_id: int, title: str = "Invoice", content: str = "", **extra: Any
) -> dict[str, Any]:
    return {
        "id": doc_id,
        "title": title,
        "content": content,
        "created": "2026-09-15",
        "created_date": "2026-09-15",
        "added": "2026-09-16T10:00:00+02:00",
        "modified": "2026-09-16T10:00:00+02:00",
        "correspondent": 3,
        "document_type": None,
        "storage_path": None,
        "tags": [1, 2],
        "archive_serial_number": None,
        "original_file_name": "invoice.pdf",
        "page_count": 2,
        "mime_type": "application/pdf",
        "notes": [],
        "custom_fields": [],
        **extra,
    }
