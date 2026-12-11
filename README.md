# paperless-mcp

A [Model Context Protocol](https://modelcontextprotocol.io) (MCP) server for
[Paperless-ngx](https://docs.paperless-ngx.com/). It lets an MCP host such as Claude Code
search your document archive, read OCR text, and upload new documents.

> **Status:** pre-alpha. Search, read and upload work; hardening is next (see [`PLAN.md`](PLAN.md)).

## Tools

| Tool                   | Description                                                                 |
| ---------------------- | --------------------------------------------------------------------------- |
| `list_tags`            | Tags with IDs and document counts (optional name filter)                    |
| `list_correspondents`  | Correspondents with IDs, document counts and last correspondence date       |
| `search_documents`     | Full-text search and/or filter by tags, correspondent, type and date range; returns compact summaries without OCR text |
| `get_document_content` | A document's metadata and OCR text, windowed via `offset` / `max_chars`     |
| `upload_document`      | Upload a local PDF or image (by absolute path) with optional title, correspondent, document type, tags and date |
| `get_upload_status`    | Follow an upload's background processing; reports the new document ID when done |

Only `upload_document` changes anything; every other tool is read-only. Requires Paperless-ngx
2.16 or newer (REST API version 9).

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

## Using it with Claude Code

Register it from the command line:

```bash
mkdir -p ~/mcp-inbox
claude mcp add paperless \
  -e PAPERLESS_URL=https://paperless.example.com \
  -e PAPERLESS_TOKEN=your-token \
  -e PAPERLESS_ALLOWED_UPLOAD_DIR="$HOME/mcp-inbox" \
  -- uv run --directory /path/to/paperless-mcp paperless-mcp
```

or with a project-scoped `.mcp.json`, as in [`examples/mcp.json`](examples/mcp.json). Claude Code
expands `${VAR}` from your environment, so the token stays out of the file.

### Archiving email attachments

Paired with an email/IMAP MCP server that can save attachments to disk, Claude Code can
file invoices from your mailbox end to end:

> Find the invoices I received from ACME Hosting this month, save the PDF attachments to
> ~/mcp-inbox, then upload them to Paperless with the "Invoice" tag and ACME as correspondent.

Claude looks up the tag and correspondent IDs, calls `upload_document` for each file, and
follows `get_upload_status` until Paperless reports the new document IDs, which it can then read
with `get_document_content`. MCP servers cannot talk to each other: the file on disk is the
hand-off, so point the email server's download directory at `PAPERLESS_ALLOWED_UPLOAD_DIR`.

## Security

`upload_document` takes a file path chosen by the LLM, which may have read attacker-controlled
text (an email body, a document's OCR content). The server therefore:

- accepts only absolute paths, and with `PAPERLESS_ALLOWED_UPLOAD_DIR` set, only files that are
  inside that directory once symlinks and `..` are resolved. **Set it.** Without it, any PDF or
  image readable by the user can be uploaded, and the server logs a warning at startup;
- identifies files by their content signature, not their extension, and accepts only PDF,
  PNG, JPEG, TIFF, GIF and WebP, so a private key renamed `invoice.pdf` is refused;
- never includes the API token in error messages returned to the model.

The upload directory must exist when the server starts. Avoid `/tmp`, which is emptied on reboot.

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
  uploads.py   # validation of local files before upload (security boundary)
examples/      # sample Claude Code .mcp.json
tests/         # pytest + pytest-asyncio + respx
```

## License

[MIT](LICENSE)
