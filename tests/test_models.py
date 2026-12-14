"""Pure model logic: no HTTP, no MCP."""

import pytest

from paperless_mcp.models import SNIPPET_CHARS, SearchHit, SearchMatch, plain_snippet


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
