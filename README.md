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
| `list_document_types`  | Document types (Invoice, Receipt, ...) with IDs and document counts         |
| `search_documents`     | Full-text search and/or filter by tags, correspondent, type and date range, sorted by relevance, newest or oldest; returns compact summaries (no OCR text, a short snippet per full-text hit) |
| `get_document_content` | A document's metadata and OCR text, windowed via `offset` / `max_chars`     |
| `upload_document`      | Upload a local PDF or image (by absolute path) with optional title, correspondent, document type, tags and date |
| `get_upload_status`    | Follow an upload's background processing; reports the new document ID when done |
| `update_document`      | Change a document's title, correspondent, type, date or ASN, add/remove tags, or clear fields; returns a before → after list |
| `create_label`         | Create a tag (optionally nested under a parent), correspondent or document type |
| `rename_label`         | Rename a tag, correspondent or document type everywhere it is used          |
| `delete_label`         | Delete a tag, correspondent or document type that no document uses         |

Documents in results name their tags, correspondent and document type (`{"id": 12, "name":
"Invoices"}`), so the model can read them without lookup calls. Names come from a 60-second
in-memory cache, refreshed whenever a label tool changes something. `upload_document`,
`update_document` and the `*_label` tools change data; every other tool is read-only. Requires Paperless-ngx 2.16 or newer (REST API version 9).

## Resources

| URI                             | Description                                                     |
| ------------------------------- | --------------------------------------------------------------- |
| `paperless://metadata/overview` | JSON with every tag, correspondent and document type and its ID |

Tools are called by the model; resources are context the *user* attaches. In Claude Code, type
`@paperless:` and pick the overview: the model then filters by ID without spending lookup calls.
Reads carry a 60-second cache hint for clients on MCP protocol 2026-07-28.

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
| `MCP_AUTH_TOKEN`               | HTTP     | Bearer token clients must send over HTTP (32+ characters). Required unless listening on loopback only |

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

### Over HTTP

With `--transport streamable-http` the server listens for MCP at `http://HOST:PORT/mcp`, so one
deployment can serve hosts on other machines: a shared chat UI, an agent platform, or Claude
Code on a laptop.

```bash
export MCP_AUTH_TOKEN=$(openssl rand -hex 32)
uv run paperless-mcp --transport streamable-http                  # 127.0.0.1:8000
uv run paperless-mcp --transport streamable-http --host 0.0.0.0 \
  --allowed-host mcp.example.com                                   # reachable from the network
```

| Option                    | Default     | Description                                                     |
| ------------------------- | ----------- | --------------------------------------------------------------- |
| `--host`                  | `127.0.0.1` | Address to listen on. Any non-loopback address requires `MCP_AUTH_TOKEN` |
| `--port`                  | `8000`      | Port to listen on                                               |
| `--allowed-host HOST`     | none        | Repeatable. Reject requests whose `Host` header is not listed (e.g. `mcp.example.com`, `mcp.example.com:*`) |

Clients authenticate with `Authorization: Bearer $MCP_AUTH_TOKEN`; `GET /healthz` is open, for
load balancers and container health checks. The server is stateless (every request stands
alone, with plain JSON responses), so it runs behind any reverse proxy and can be scaled to
several replicas without sticky sessions. Terminate TLS at that proxy: the token must not cross
a network in clear text.

Over HTTP, `upload_document` and `get_upload_status` are only offered when
`PAPERLESS_ALLOWED_UPLOAD_DIR` is set: file paths refer to the server's filesystem, not the
user's, so uploads only make sense from a folder both sides share (e.g. a scanner's output).

### Docker

The image runs the HTTP transport as a non-root user:

```bash
docker build -t paperless-mcp .
docker run -d --name paperless-mcp -p 127.0.0.1:8000:8000 --env-file .env paperless-mcp
```

`--env-file .env` must include `MCP_AUTH_TOKEN`: inside the container the server listens on all
interfaces, and it refuses to start without a token. `-p 127.0.0.1:8000:8000` publishes the port
on this machine only; put a TLS reverse proxy in front for remote clients. Options go after the
image name, e.g. `docker run ... paperless-mcp --transport streamable-http --host 0.0.0.0
--allowed-host mcp.example.com`. For uploads, mount the shared folder and set
`PAPERLESS_ALLOWED_UPLOAD_DIR` to its path inside the container.

## Using it with Claude Code

Register it from the command line:

```bash
mkdir -p ~/mcp-inbox
claude mcp add paperless --scope user \
  -- uv run --directory /path/to/paperless-mcp paperless-mcp
```

`uv run --directory` starts the server from the repository, so it reads the `.env` file there.
Prefer that over passing `-e PAPERLESS_TOKEN=...`, which stores the token in plain text in
`~/.claude.json`. The server only runs while a Claude Code session is open: each session starts
its own process over stdio and stops it on exit, so there is no daemon to manage.

or with a project-scoped `.mcp.json`, as in [`examples/mcp.json`](examples/mcp.json). Claude Code
expands `${VAR}` from your environment, so the token stays out of the file.

To use a server running over HTTP instead (on another machine, or in Docker):

```bash
claude mcp add paperless --scope user --transport http http://127.0.0.1:8000/mcp \
  --header "Authorization: Bearer $MCP_AUTH_TOKEN"
```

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

`update_document` is limited to metadata. It cannot change a document's text, file, owner,
permissions or custom fields, and it cannot delete anything. Tags are added or removed, never
replaced, so a partial tag list cannot wipe the rest. Every change is checked before it is
sent, unknown IDs are refused, and the result lists the previous values so an edit can be
undone. It is annotated as destructive, which MCP hosts can use to ask for confirmation first.

The label tools are limited the same way:

- `create_label` refuses a name that already exists for that kind, ignoring case, so "Acme"
  cannot appear next to "ACME". New labels have no matching rule, so Paperless never assigns
  them to documents on its own; switch one to "Auto" in the Paperless UI if you want that.
- `rename_label` refuses a name taken by another label and reports the old name.
- `delete_label` deletes only labels that no document uses, and never an inbox tag or a tag
  with child tags (Paperless would delete those children too). Paperless counts only
  documents the token can see and leaves out the trash: an "unused" tag can still be on a
  trashed document, or on another user's document if the token is not an admin's, and
  deleting it removes it there too.

### Over HTTP

stdio needs no authentication: only the host that started the process can talk to it. An HTTP
endpoint can be reached by anyone on the network, and every caller acts with the server's
Paperless token. So:

- the server refuses to listen on anything but a loopback address without `MCP_AUTH_TOKEN`,
  which is compared in constant time and never logged;
- `--allowed-host` rejects requests for other host names, which blocks DNS rebinding (a web page
  tricking a browser into calling the server); on loopback this protection is automatic;
- path-based uploads are off unless an upload folder is configured.

`MCP_AUTH_TOKEN` is one shared secret: everyone who has it is the same Paperless user. That
suits a single user or a small team that already shares one Paperless account. Per-user
identity (OAuth, each user acting as themselves in Paperless) is planned.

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
  server.py    # MCP transport layer: builds the MCPServer, registers tools/resources, entry point
  http_transport.py  # Streamable HTTP: ASGI app, bearer-token check, uvicorn runner
  client.py    # async Paperless-ngx HTTP client (no MCP knowledge)
  models.py    # Pydantic models for API data, queries and tool results
  metadata.py  # short-lived cache that puts names on tag/correspondent/type IDs
  uploads.py   # validation of local files before upload (security boundary)
examples/      # sample Claude Code .mcp.json
Dockerfile     # multi-stage image running the HTTP transport
tests/         # pytest + pytest-asyncio + respx
```

## License

[MIT](LICENSE)
