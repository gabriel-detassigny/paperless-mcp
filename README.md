# paperless-mcp

A [Model Context Protocol](https://modelcontextprotocol.io) (MCP) server for
[Paperless-ngx](https://docs.paperless-ngx.com/). It lets an MCP host such as Claude Code
search your document archive, read OCR text, and upload new documents.

> **Status:** pre-alpha. Read-only tools are available; uploads are next (see [`PLAN.md`](PLAN.md)).

## Tools

| Tool                   | Description                                                                 |
| ---------------------- | --------------------------------------------------------------------------- |
| `list_tags`            | Tags with IDs and document counts (optional name filter)                    |
| `list_correspondents`  | Correspondents with IDs, document counts and last correspondence date       |
| `search_documents`     | Full-text search and/or filter by tags, correspondent, type and date range; returns compact summaries without OCR text |
| `get_document_content` | A document's metadata and OCR text, windowed via `offset` / `max_chars`     |

All tools are read-only. Requires Paperless-ngx 2.16 or newer (REST API version 9).

## Requirements

- Python 3.12+
- [`uv`](https://docs.astral.sh/uv/)
- A Paperless-ngx instance and an API token

## Configuration

Configuration is read from environment variables (or a `.env` file in the working directory):

| Variable                       | Required | Description                                                    |
| ------------------------------ | -------- | -------------------------------------------------------------- |
| `PAPERLESS_URL`                | yes      | Base URL of your Paperless-ngx instance                        |
| `PAPERLESS_TOKEN`              | yes      | API token (Paperless UI → My Profile → API Auth Token)         |
| `PAPERLESS_ALLOWED_UPLOAD_DIR` | no       | Restrict uploads to files inside this directory (recommended)  |
| `PAPERLESS_TIMEOUT`            | no       | Per-request timeout in seconds (default `30`)                  |

```bash
cp .env.example .env   # then edit it
```

The server validates its configuration at startup and exits with a clear error if anything
is missing or invalid.

## Running

```bash
uv run paperless-mcp          # stdio transport, for use by an MCP host
```

Inspect and call the tools interactively with the [MCP Inspector](https://github.com/modelcontextprotocol/inspector)
(requires Node.js; reads configuration from `.env`):

```bash
npx @modelcontextprotocol/inspector uv run paperless-mcp
```

Register it with Claude Code:

```bash
claude mcp add paperless \
  -e PAPERLESS_URL=https://paperless.example.com \
  -e PAPERLESS_TOKEN=your-token \
  -- uv run --directory /path/to/paperless-mcp paperless-mcp
```

## Development

```bash
uv sync                 # create .venv and install all dependencies from uv.lock
uv run ruff check       # lint
uv run ruff format      # format
uv run mypy             # strict type-check (src + tests)
uv run pytest           # tests
```

CI runs the same checks on Python 3.12 and 3.13 for every push and pull request.

## Project layout

```
src/paperless_mcp/
  config.py    # Settings loaded from env via pydantic-settings
  server.py    # MCP transport layer: builds the MCPServer, registers tools, entry point
  client.py    # async Paperless-ngx HTTP client (no MCP knowledge)
  models.py    # Pydantic models for API data, queries and tool results
tests/         # pytest + pytest-asyncio + respx
```

## License

[MIT](LICENSE)
