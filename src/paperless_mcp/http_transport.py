"""Streamable HTTP transport: the ASGI app, its bearer-token check, and the uvicorn runner.

stdio needs none of this: there, the host starts the server as a child process and only that
host can talk to it. Over HTTP anyone who can reach the port can, so this module adds what a
network service needs: authentication, Host header checks and a health endpoint.
"""

import hmac
import ipaddress
from dataclasses import dataclass

import anyio
import uvicorn
from mcp.server.mcpserver import MCPServer
from mcp.server.transport_security import TransportSecuritySettings
from pydantic import SecretStr
from starlette.applications import Starlette
from starlette.datastructures import Headers
from starlette.requests import Request
from starlette.responses import PlainTextResponse, Response
from starlette.types import ASGIApp, Receive, Scope, Send

MCP_PATH = "/mcp"
HEALTH_PATH = "/healthz"
DEFAULT_HOST = "127.0.0.1"
DEFAULT_PORT = 8000


class ConfigurationError(Exception):
    """The HTTP options are unsafe or inconsistent; the message says how to fix them."""


@dataclass(frozen=True, slots=True)
class HttpOptions:
    """Where and how to serve MCP over HTTP."""

    host: str = DEFAULT_HOST
    port: int = DEFAULT_PORT
    allowed_hosts: tuple[str, ...] = ()
    auth_token: SecretStr | None = None

    def check(self) -> None:
        """Refuse to expose an unauthenticated endpoint beyond this machine.

        The server holds a Paperless token that can read and change documents, so an open
        port would hand that access to anyone on the network.
        """
        if self.auth_token is None and not is_loopback(self.host):
            raise ConfigurationError(
                f"Refusing to listen on {self.host} without MCP_AUTH_TOKEN: anyone who can "
                "reach the port could read and change your documents. Set MCP_AUTH_TOKEN "
                f"(e.g. `openssl rand -hex 32`), or listen on {DEFAULT_HOST} only."
            )


def is_loopback(host: str) -> bool:
    """True if ``host`` only accepts connections from this machine."""
    if host == "localhost":
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


class BearerTokenMiddleware:
    """Require ``Authorization: Bearer <token>`` on every HTTP request but public paths.

    A pure ASGI middleware (the equivalent of a PSR-15 middleware): it sees the raw request
    before routing and either answers 401 itself or passes the request on untouched.
    """

    def __init__(self, app: ASGIApp, *, token: SecretStr, public_paths: frozenset[str]) -> None:
        self._app = app
        self._expected = token.get_secret_value().encode()
        self._public_paths = public_paths

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http" or scope["path"] in self._public_paths:
            await self._app(scope, receive, send)
            return
        if not self._authorized(Headers(scope=scope).get("authorization")):
            response = PlainTextResponse(
                "Missing or invalid bearer token.",
                status_code=401,
                headers={"WWW-Authenticate": 'Bearer realm="paperless-mcp"'},
            )
            await response(scope, receive, send)
            return
        await self._app(scope, receive, send)

    def _authorized(self, header: str | None) -> bool:
        scheme, _, credentials = (header or "").partition(" ")
        # Constant-time comparison, so response timing does not reveal how much of a guess
        # matched.
        return scheme.lower() == "bearer" and hmac.compare_digest(
            credentials.strip().encode(), self._expected
        )


async def _health(_: Request) -> Response:
    # Liveness only: it does not call Paperless, so an orchestrator will not restart a
    # healthy server just because Paperless is down.
    return PlainTextResponse("ok")


def build_app[S](server: MCPServer[S], options: HttpOptions) -> Starlette:
    """The ASGI application serving ``server`` at ``/mcp``, plus ``/healthz``.

    Stateless with plain JSON responses: no tool here sends progress or asks the client
    anything mid-call, so each request stands alone. Any replica can then answer any
    request, and proxies need no sticky sessions or SSE support.
    """

    # Not a decorator: the SDK's custom_route is untyped, which mypy --strict rejects there.
    server.custom_route(HEALTH_PATH, methods=["GET"], include_in_schema=False)(_health)
    security = (
        TransportSecuritySettings(
            enable_dns_rebinding_protection=True, allowed_hosts=list(options.allowed_hosts)
        )
        if options.allowed_hosts
        else None  # The SDK enables protection itself when bound to a loopback address.
    )
    app = server.streamable_http_app(
        streamable_http_path=MCP_PATH,
        stateless_http=True,
        json_response=True,
        transport_security=security,
        host=options.host,
    )
    if options.auth_token is not None:
        app.add_middleware(
            BearerTokenMiddleware,
            token=options.auth_token,
            public_paths=frozenset({HEALTH_PATH}),
        )
    return app


def serve[S](server: MCPServer[S], options: HttpOptions) -> None:
    """Serve over Streamable HTTP until interrupted (SIGINT/SIGTERM)."""
    options.check()
    config = uvicorn.Config(
        build_app(server, options),
        host=options.host,
        port=options.port,
        log_level="info",
        server_header=False,
    )
    anyio.run(uvicorn.Server(config).serve)
