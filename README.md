# paperless-mcp

A [Model Context Protocol](https://modelcontextprotocol.io) (MCP) server for
[Paperless-ngx](https://docs.paperless-ngx.com/). It lets an MCP host such as Claude Code
search your document archive, read OCR text, and upload new documents.

> **Status:** pre-alpha. The project scaffold is in place; Paperless tools are being added
> milestone by milestone (see [`PLAN.md`](PLAN.md)).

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

```bash
cp .env.example .env   # then edit it
```

The server validates its configuration at startup and exits with a clear error if anything
is missing or invalid.

## Running

```bash
uv run paperless-mcp          # stdio transport, for use by an MCP host
uv run mcp dev src/paperless_mcp/server.py   # MCP Inspector (once tools exist)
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
  client.py    # (Milestone 1) async Paperless-ngx HTTP client
  models.py    # (Milestone 1) Pydantic domain models
tests/         # pytest + pytest-asyncio + respx
```

## License

[MIT](LICENSE)
