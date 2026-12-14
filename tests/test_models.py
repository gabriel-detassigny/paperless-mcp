"""Pure model logic: no HTTP, no MCP."""

import re
from datetime import date
from typing import Any

import pytest
from pydantic import ValidationError

from paperless_mcp.models import (
    SNIPPET_CHARS,
    Document,
    DocumentChanges,
    DocumentInfo,
    Ref,
    SearchHit,
    SearchMatch,
    describe_changes,
    plain_snippet,
)
from tests.conftest import document


@pytest.mark.parametrize(
    ("fragment", "expected"),
    [
        ("<b>Invoice</b> for <b>hosting</b>", "Invoice for hosting"),
        ("AT&amp;T &lt;billing&gt;", "AT&T <billing>"),  # unescaped after tags are removed
        ("line one\n\n   line\ttwo ", "line one line two"),
        ("", ""),
    ],
)
def test_plain_snippet(fragment: str, expected: str) -> None:
    assert plain_snippet(fragment) == expected


def test_plain_snippet_is_capped() -> None:
    snippet = plain_snippet("word " * 100)

    assert len(snippet) <= SNIPPET_CHARS
    assert snippet.endswith("…")


def test_search_match_from_hit() -> None:
    hit = SearchHit(score=1.5, rank=3, highlights="<b>VAT</b> 20%")

    assert SearchMatch.from_hit(hit) == SearchMatch(score=1.5, snippet="VAT 20%")


# --------------------------------------------------------------------------- document updates


def current(**fields: Any) -> Document:
    return Document.model_validate(document(7, **fields))


@pytest.mark.parametrize(
    ("changes", "message"),
    [
        ({}, "No changes requested"),
        ({"add_tag_ids": [], "remove_tag_ids": []}, "No changes requested"),
        ({"add_tag_ids": [1, 2], "remove_tag_ids": [2]}, "[2] are in both"),
        ({"correspondent_id": 3, "clear": ["correspondent"]}, "both set and cleared"),
        ({"title": ""}, "at least 1 character"),
        ({"archive_serial_number": -1}, "greater than or equal to 0"),
        ({"clear": ["title"]}, "Input should be"),  # a title cannot be cleared
    ],
)
def test_document_changes_rejects(changes: dict[str, Any], message: str) -> None:
    with pytest.raises(ValidationError, match=re.escape(message)):
        DocumentChanges(**changes)


def test_patch_contains_only_real_changes() -> None:
    doc = current(title="Old", correspondent=3, tags=[1, 2], archive_serial_number=None)
    changes = DocumentChanges(
        title="New", correspondent_id=3, created=date(2026, 1, 31), archive_serial_number=None
    )

    # correspondent is already 3: not sent. created differs from the 2026-09-15 fixture.
    assert changes.patch_for(doc) == {"title": "New", "created": "2026-01-31"}


def test_patch_merges_tags_instead_of_replacing() -> None:
    doc = current(tags=[1, 2, 3])

    patch = DocumentChanges(add_tag_ids=[4, 2, 4], remove_tag_ids=[1]).patch_for(doc)

    assert patch == {"tags": [2, 3, 4]}  # kept order, no duplicates, 1 removed


def test_patch_skips_tag_changes_that_change_nothing() -> None:
    doc = current(tags=[1, 2])

    assert DocumentChanges(add_tag_ids=[1], remove_tag_ids=[9]).patch_for(doc) == {}


def test_patch_clears_fields_with_null() -> None:
    doc = current(correspondent=3, document_type=None)

    patch = DocumentChanges(clear=["correspondent", "document_type"]).patch_for(doc)

    assert patch == {"correspondent": None}  # document_type was already unset


def test_describe_changes() -> None:
    before = DocumentInfo(
        id=7,
        title="Scan 0042",
        created=date(2026, 9, 15),
        correspondent=Ref(id=3, name="ACME"),
        tags=[Ref(id=1, name="Inbox"), Ref(id=2, name=None)],
    )
    after = before.model_copy(
        update={
            "title": "Hosting invoice",
            "correspondent": None,
            "tags": [Ref(id=2, name=None), Ref(id=12, name="Invoices")],
        }
    )

    assert describe_changes(before, after) == [
        'title: "Scan 0042" -> "Hosting invoice"',
        "correspondent: ACME (3) -> none",
        "tags: +Invoices (12), -Inbox (1)",
    ]
    assert describe_changes(before, before) == []
