"""Smoke tests for the MCP server wiring (no Paperless HTTP calls yet)."""

import pytest
from mcp.client import Client

from paperless_mcp import __version__
from paperless_mcp.config import Settings
from paperless_mcp.server import SERVER_NAME, create_server, main


@pytest.fixture
def settings() -> Settings:
    return Settings(url="https://paperless.example.test", token="test-token")  # type: ignore[arg-type]


async def test_server_completes_mcp_handshake(settings: Settings) -> None:
    """A real in-memory MCP client can initialize against the server."""
    server = create_server(settings)

    async with Client(server) as client:
        assert client.server_info is not None
        assert client.server_info.name == SERVER_NAME
        assert client.server_info.version == __version__
        tools = await client.list_tools()

    assert tools.tools == []  # tools arrive in Milestone 1


def test_main_exits_cleanly_on_invalid_config(capsys: pytest.CaptureFixture[str]) -> None:
    with pytest.raises(SystemExit) as exc_info:
        main()

    assert exc_info.value.code == 2
    captured = capsys.readouterr()
    assert captured.out == ""  # stdout must stay clean: it is the JSON-RPC channel
    assert "invalid configuration" in captured.err
