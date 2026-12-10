"""MCP server exposing a Paperless-ngx instance to LLM hosts."""

from importlib.metadata import version

__version__ = version("paperless-mcp")

__all__ = ["__version__"]
