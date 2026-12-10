"""MCP transport layer: builds the ``MCPServer`` and registers tools.

Business logic lives in ``client.py`` (Paperless HTTP API) and ``models.py``
(domain types); this module only adapts them to the MCP protocol.
"""

import sys

from mcp.server.mcpserver import MCPServer
from pydantic import ValidationError

from paperless_mcp import __version__
from paperless_mcp.config import Settings

SERVER_NAME = "paperless-mcp"

INSTRUCTIONS = "Tools for searching, reading and uploading documents in a Paperless-ngx archive."


def create_server(settings: Settings) -> MCPServer:
    """Build a configured MCP server.

    ``settings`` is the dependency-injection seam: Milestone 1 will use it to
    construct the Paperless API client that tools delegate to.
    """
    _ = settings  # wired into the API client in Milestone 1
    return MCPServer(name=SERVER_NAME, version=__version__, instructions=INSTRUCTIONS)


def main() -> None:
    """Console-script entry point: validate config, then serve over stdio."""
    try:
        settings = Settings()
    except ValidationError as exc:
        # stdout is the JSON-RPC channel on stdio transport: diagnostics go to stderr.
        print(f"paperless-mcp: invalid configuration\n{exc}", file=sys.stderr)
        raise SystemExit(2) from exc

    create_server(settings).run(transport="stdio")
