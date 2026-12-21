"""Streamable HTTP transport: a real MCP client talking to the ASGI app over HTTP.

The app runs in-process (``httpx2.ASGITransport``): no socket, but the full HTTP stack
(middleware, routing, the SDK's session manager) handles each request. The SDK's client uses
``httpx2``, which respx does not intercept, while the server's Paperless calls use ``httpx``
and stay mocked.
"""

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

import httpx2
import pytest
import respx
from mcp.client import Client
from mcp.client.streamable_http import streamable_http_client
from mcp.server.mcpserver import MCPServer
from pydantic import SecretStr
from starlette.applications import Starlette

from paperless_mcp.config import Settings
from paperless_mcp.http_transport import (
    ConfigurationError,
    HttpOptions,
    build_app,
    is_loopback,
)
from paperless_mcp.server import AppState, create_server, main
from tests.conftest import page, tag

AUTH_TOKEN = "a" * 40
LOCAL = "http://127.0.0.1:8000"
INITIALIZE = {
    "jsonrpc": "2.0",
    "id": 1,
    "method": "initialize",
    "params": {
        "protocolVersion": "2025-11-25",
        "capabilities": {},
        "clientInfo": {"name": "test", "version": "0"},
    },
}

type Server = MCPServer[AppState]


@asynccontextmanager
async def running(app: Starlette) -> AsyncIterator[httpx2.AsyncClient]:
    """Run the app's lifespan (which starts the MCP session manager) and yield an HTTP client."""
    async with (
        app.router.lifespan_context(app),
        httpx2.AsyncClient(transport=httpx2.ASGITransport(app=app), base_url=LOCAL) as http,
    ):
        yield http


def bearer(token: str = AUTH_TOKEN) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


@pytest.fixture
def options() -> HttpOptions:
    return HttpOptions(auth_token=SecretStr(AUTH_TOKEN))


@pytest.fixture
def server(settings: Settings) -> Server:
    return create_server(settings, uploads=False)


async def test_tools_work_over_http(
    server: Server, options: HttpOptions, paperless_api: respx.MockRouter
) -> None:
    paperless_api.get("/api/tags/").respond(json=page([tag(1, "Invoices", 4)]))
    app = build_app(server, options)

    async with running(app) as http:
        http.headers.update(bearer())
        async with Client(streamable_http_client(f"{LOCAL}/mcp", http_client=http)) as mcp:
            tools = {tool.name for tool in (await mcp.list_tools()).tools}
            result = await mcp.call_tool("list_tags", {})

    assert "upload_document" not in tools
    assert result.structured_content == {
        "result": [{"id": 1, "name": "Invoices", "document_count": 4, "parent": None}]
    }


@pytest.mark.parametrize(
    "headers",
    [
        {},
        bearer("wrong-token"),
        {"Authorization": f"Basic {AUTH_TOKEN}"},
        {"Authorization": AUTH_TOKEN},
    ],
    ids=["missing", "wrong", "wrong-scheme", "no-scheme"],
)
async def test_requests_without_the_token_are_refused(
    server: Server, options: HttpOptions, headers: dict[str, str]
) -> None:
    async with running(build_app(server, options)) as http:
        response = await http.post("/mcp", json=INITIALIZE, headers=headers)

    assert response.status_code == 401
    assert response.headers["WWW-Authenticate"].startswith("Bearer")


async def test_health_needs_no_token(server: Server, options: HttpOptions) -> None:
    async with running(build_app(server, options)) as http:
        response = await http.get("/healthz")

    assert (response.status_code, response.text) == (200, "ok")


async def test_unexpected_host_header_is_refused(server: Server) -> None:
    options = HttpOptions(
        host="0.0.0.0",  # noqa: S104 - the container case
        allowed_hosts=("mcp.example.test",),
        auth_token=SecretStr(AUTH_TOKEN),
    )
    async with running(build_app(server, options)) as http:
        allowed = await http.post(
            "/mcp", json=INITIALIZE, headers={**bearer(), "Host": "mcp.example.test"}
        )
        rebound = await http.post(
            "/mcp", json=INITIALIZE, headers={**bearer(), "Host": "attacker.example"}
        )

    assert allowed.status_code == 200
    assert rebound.status_code == 421


# --------------------------------------------------------------------------- options


@pytest.mark.parametrize(
    ("host", "loopback"),
    [
        ("127.0.0.1", True),
        ("::1", True),
        ("localhost", True),
        ("0.0.0.0", False),  # noqa: S104
        ("192.168.1.20", False),
        ("mcp.example.test", False),
    ],
)
def test_only_loopback_hosts_may_skip_the_token(host: str, loopback: bool) -> None:
    assert is_loopback(host) is loopback
    if loopback:
        HttpOptions(host=host).check()
    else:
        with pytest.raises(ConfigurationError, match="without MCP_AUTH_TOKEN"):
            HttpOptions(host=host).check()
    HttpOptions(host=host, auth_token=SecretStr(AUTH_TOKEN)).check()


# --------------------------------------------------------------------------- entry point


@pytest.fixture
def served(monkeypatch: pytest.MonkeyPatch) -> list[tuple[Server, HttpOptions]]:
    """Capture what main() would serve over HTTP instead of starting uvicorn."""
    calls: list[tuple[Server, HttpOptions]] = []
    monkeypatch.setattr(
        "paperless_mcp.server.serve_http", lambda server, options: calls.append((server, options))
    )
    return calls


@pytest.mark.usefixtures("base_env")
def test_main_refuses_a_public_address_without_a_token(
    served: list[Any], capsys: pytest.CaptureFixture[str]
) -> None:
    with pytest.raises(SystemExit) as exc_info:
        main(["--transport", "streamable-http", "--host", "0.0.0.0"])  # noqa: S104

    assert exc_info.value.code == 2
    assert "without MCP_AUTH_TOKEN" in capsys.readouterr().err
    assert served == []


@pytest.mark.usefixtures("base_env")
def test_main_rejects_a_short_token_without_echoing_it(
    served: list[Any], capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("MCP_AUTH_TOKEN", "short-secret")

    with pytest.raises(SystemExit):
        main(["--transport", "streamable-http"])

    err = capsys.readouterr().err
    assert "auth_token" in err
    assert "short-secret" not in err
    assert served == []


@pytest.mark.usefixtures("base_env")
async def test_main_serves_http_without_upload_tools_by_default(
    served: list[tuple[Server, HttpOptions]],
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("MCP_AUTH_TOKEN", AUTH_TOKEN)

    main(
        [
            "--transport", "streamable-http",
            "--host", "0.0.0.0",  # noqa: S104
            "--port", "9000",
            "--allowed-host", "mcp.example.test",
        ]
    )  # fmt: skip

    [(server, options)] = served
    assert (options.host, options.port, options.allowed_hosts) == (
        "0.0.0.0",  # noqa: S104
        9000,
        ("mcp.example.test",),
    )
    tools = {tool.name for tool in await server.list_tools()}
    assert not tools & {"upload_document", "get_upload_status"}
    assert "upload_document" not in (server.instructions or "")
    assert "upload tools are disabled" in capsys.readouterr().err


@pytest.mark.usefixtures("base_env")
async def test_main_keeps_uploads_over_http_with_a_shared_folder(
    served: list[tuple[Server, HttpOptions]], monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setenv("PAPERLESS_ALLOWED_UPLOAD_DIR", str(tmp_path))

    main(["--transport", "streamable-http"])

    [(server, _)] = served
    assert "upload_document" in {tool.name for tool in await server.list_tools()}
