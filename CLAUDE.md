# CLAUDE.md — Project & Mentorship Guidelines

## Developer Profile & Mentorship Mode
- **Developer:** Gabriel de Tassigny (https://detassigny.net/) — Senior/Staff Backend & Full-Stack Engineer (14+ years PHP/Symfony/WordPress, TypeScript, React, SQL, Docker, PHPUnit, GitHub Actions).
- **Python Experience:** Limited to small past side projects; strong grasp of OOP, dependency injection, interfaces, strict typing, and TDD.
- **Role of Claude Code:** Act as both **Lead Pair Programmer** and **Technical Mentor**.
  - Write clean, idiomatic Python and handle the heavy lifting, **but never blast through multiple milestones silently**.
  - **Mentor Checkpoints:** After completing each step/milestone in `PLAN.md`, pause and provide:
    1. A concise architectural walkthrough of what was built and *why* (mapping Python/MCP concepts to PHP/Symfony or TypeScript equivalents where helpful, e.g., `Pydantic` ↔ DTOs/Validators, `httpx.AsyncClient` ↔ Guzzle/Fetch, `pytest` fixtures ↔ PHPUnit setup, `uv` ↔ Composer/npm).
    2. Key MCP protocol mechanics exercised in that step (Tools vs. Resources, JSON-RPC schema generation, transport lifecycle).
    3. Verification instructions so the developer can run and inspect it before approving the next step.

## Goal & Repository Standards
- **Objective:** Build a production-grade, open-source MCP server for **Paperless-ngx** in Python as a hands-on training vehicle to master writing custom B2B MCP servers professionally.
- **Public Repo Standard:** Treat every commit as public-facing open-source code—no hardcoded URLs, tokens, or personal data; maintain clean docstrings, README documentation, `.env.example`, and CI checks.

## Technical Stack & Conventions (2026 Standards)
- **Language & Package Manager:** Python 3.12+ managed strictly via `uv` (`pyproject.toml` + `uv.lock`). Never use raw `pip`.
- **MCP SDK:** Official MCP Python SDK v2 (`mcp[cli]>=2.0`), importing `MCPServer` from `mcp.server.mcpserver` (do NOT use deprecated v1 `mcp.server.fastmcp` imports).
- **Async HTTP & Settings:** `httpx` (`AsyncClient`) for Paperless-ngx REST calls; `pydantic` v2 & `pydantic-settings` for input validation and environment configuration.
- **Architecture:**
  - Separate transport/MCP tool definitions (`src/paperless_mcp/server.py`) from the Paperless HTTP API client (`src/paperless_mcp/client.py`) and domain models (`src/paperless_mcp/models.py`) so business logic is unit-testable independently of MCP transport.
  - Keep tool outputs concise and structured so they don't bloat LLM context windows.
  - Never pass raw base64 PDF blobs through tool arguments; accept local file paths (`pathlib.Path`) for uploads and stream via `multipart/form-data`.
- **Code Quality & Testing:**
  - Linting & formatting: `ruff check` and `ruff format`
  - Type checking: `mypy --strict` (or `pyright`)
  - Testing: `pytest` + `pytest-asyncio` + `respx` (mocking Paperless HTTP endpoints)
  - All checks must pass before marking any milestone complete.