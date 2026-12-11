# PLAN.md — Paperless-ngx MCP Server Roadmap

## Context & End-to-End Target Scenario (Milestone 1)
I self-host **Paperless-ngx** at home and use **Claude Code** as my MCP host alongside an existing email/IMAP MCP server.
**Target Workflow:**
1. Ask Claude Code to search my mailbox (via the existing email MCP) for specific invoices/receipts and save matching PDF attachments to a local staging directory (e.g., `/tmp/mcp-inbox/`).
2. Claude Code calls **this Paperless-ngx MCP server** to inspect existing tags/correspondents, upload the staged PDF with appropriate metadata, and archive it.
3. Later, ask Claude Code natural-language questions (e.g., *"Find my Q3 cloud hosting invoices and sum the VAT"*), triggering search and OCR text retrieval tools on this MCP server.

---

## Milestones

### Milestone 0: Project Scaffold & Tooling Setup
- Initialize repo structure (`src/paperless_mcp/`, `tests/`, `.github/workflows/ci.yml`, `.env.example`, `README.md`, `.gitignore`).
- Configure `uv` with `mcp[cli]`, `httpx`, `pydantic`, `pydantic-settings`, and dev dependencies (`pytest`, `pytest-asyncio`, `respx`, `ruff`, `mypy`).
- Implement `Settings` via `pydantic-settings` (`PAPERLESS_URL`, `PAPERLESS_TOKEN`, optional `PAPERLESS_ALLOWED_UPLOAD_DIR` for path-traversal safety).
- **Checkpoint:** Explain project layout, `pyproject.toml`, `uv`, and `pydantic-settings`. Verify `uv run ruff check`, `uv run mypy src`, and `uv run pytest` pass.

### Milestone 1: Core Paperless-ngx API Client & Read Tools (Search & Retrieval)
- Build async `PaperlessClient` wrapping:
  - `GET /api/tags/` and `GET /api/correspondents/` (list metadata so the LLM maps names to integer IDs without guessing).
  - `GET /api/documents/?query=...` (search documents with filters for query text, tags, correspondent, and page size; return compact summaries without full OCR text).
  - `GET /api/documents/{id}/` (retrieve full document details + extracted OCR `content` text for a specific ID).
- Expose corresponding MCP tools (`list_tags`, `list_correspondents`, `search_documents`, `get_document_content`) with clear Pydantic descriptions and error handling.
- Write `respx`-mocked unit tests covering auth headers (`Authorization: Token ...`), pagination/empty results, and HTTP error responses (401/404/500).
- **Checkpoint:** Walkthrough of async `httpx`, Pydantic schema generation for MCP tools, and testing with `uv run mcp dev` (MCP Inspector) and Claude Code.

### Milestone 2: Document Upload Tool & End-to-End Mailbox Workflow
- Implement `upload_document` in `PaperlessClient` (`POST /api/documents/post_document/` using `multipart/form-data`):
  - Accept a local `file_path`, optional `title`, `correspondent_id`, `document_type_id`, `tag_ids`, and `created` date.
  - Validate that the file exists, is a readable file (PDF/image), and respects any configured staging directory boundary.
- Expose `upload_document` MCP tool and write unit tests verifying multipart payload formatting and error handling.
- Add `.mcp.json` example / README instructions showing how to wire this server into Claude Code alongside an email/IMAP MCP server.
- **Checkpoint:** Live end-to-end test in Claude Code: fetch an email attachment via the email MCP -> upload to Paperless via this MCP -> query its OCR content.

### Milestone 3: B2B Hardening & Production Readiness (Post-MVP)
- Add MCP **Resources** (e.g., `paperless://metadata/overview` exposing tags/correspondents as attachable context).
- Add safe mutation tools (`update_document` via `PATCH /api/documents/{id}/`) with explicit parameter validation.
- Support **Streamable HTTP** transport (`--transport streamable-http`) + multi-stage `Dockerfile` so the same server pattern can be deployed remotely in B2B client VPCs.
- **Multi-user remote deployments** (a shared server breaks assumptions that hold under stdio, where each user runs their own process with their own env):
  - **Per-user authentication:** protect the HTTP endpoint with MCP's OAuth 2.1 authorization (server acts as a resource server validating bearer tokens).
  - **Per-user Paperless identity:** map each authenticated user to their own Paperless credentials stored server-side, so document ownership, permissions and audit trail are preserved. Never pass the client's MCP token through to Paperless (forbidden by the spec); never share one `PAPERLESS_TOKEN` across users.
  - **Disable path-based `upload_document` under HTTP by default:** `file_path` resolves on the *server's* filesystem, not the user's machine, and a shared staging folder would let users upload each other's files. Keep it for stdio.
  - **Pre-signed upload flow for remote uploads:** `create_upload(metadata)` → `{upload_id, upload_url}` (short-lived, bound to the authenticated user) → client sends bytes out-of-band (e.g. `curl -T file <upload_url>`) → `finalize_upload(upload_id)` forwards to Paperless as that user. File bytes never pass through the LLM or tool arguments.
- Finalize `README.md` (architecture diagram, setup guide, security notes, license) for public GitHub release.