# syntax=docker/dockerfile:1
# Multi-stage build: dependencies are resolved and installed with uv in a builder image, and
# only the resulting virtualenv is copied into a slim runtime image without uv or build tools.

# ----------------------------------------------------------------------------- builder
FROM ghcr.io/astral-sh/uv:0.13.6-python3.13-trixie-slim AS builder

# Compile bytecode at build time (faster start); copy instead of hardlinking from the cache
# mount; use the image's Python rather than downloading one.
ENV UV_COMPILE_BYTECODE=1 \
    UV_LINK_MODE=copy \
    UV_PYTHON_DOWNLOADS=0

WORKDIR /app

# Dependencies first, from the lockfile only: this layer is reused until uv.lock changes.
RUN --mount=type=cache,target=/root/.cache/uv \
    --mount=type=bind,source=uv.lock,target=uv.lock \
    --mount=type=bind,source=pyproject.toml,target=pyproject.toml \
    uv sync --locked --no-install-project --no-dev

# Then the project itself, installed as a regular (non-editable) package.
COPY pyproject.toml uv.lock README.md LICENSE ./
COPY src ./src
RUN --mount=type=cache,target=/root/.cache/uv \
    uv sync --locked --no-dev --no-editable

# ----------------------------------------------------------------------------- runtime
# Same Python build and path (/usr/local) as the builder, so the virtualenv works as copied.
FROM python:3.13-slim-trixie

RUN groupadd --system --gid 10001 app \
    && useradd --system --uid 10001 --gid app --no-create-home --shell /usr/sbin/nologin app

COPY --from=builder /app/.venv /app/.venv

ENV PATH="/app/.venv/bin:$PATH" \
    PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1

USER app
WORKDIR /home/app
EXPOSE 8000

HEALTHCHECK --interval=30s --timeout=5s --start-period=10s --retries=3 \
    CMD ["python", "-c", "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8000/healthz', timeout=3)"]

# Listening on all interfaces inside the container requires MCP_AUTH_TOKEN: the server
# refuses to start without it.
ENTRYPOINT ["paperless-mcp"]
CMD ["--transport", "streamable-http", "--host", "0.0.0.0", "--port", "8000"]
