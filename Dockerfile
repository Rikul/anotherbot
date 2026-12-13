FROM debian:bookworm

# apt dependencies for Python, SQLite, and common tools
RUN DEBIAN_FRONTEND=noninteractive apt update && apt install -y --no-install-recommends \
    python3 python3-pip python3-venv \
    sqlite3 \
    curl ca-certificates \
    git \
    tzdata \
    && rm -rf /var/lib/apt/lists/*

# Chromium (browser skill) and Node.js (npx-based MCP servers) are not baked in;
# install them in the running container when needed.

COPY --from=ghcr.io/astral-sh/uv:latest /uv /uvx /usr/local/bin/

WORKDIR /app

# .python-version pins the interpreter uv downloads (Debian's python3 is too
# old for requires-python); without it uv picks the newest CPython, which may
# lack prebuilt wheels (e.g. httptools) and need a C compiler.
# Dependencies first (cached layer), then the app itself, which installs the
# `anotherbot` command into /app/.venv/bin.
COPY pyproject.toml uv.lock .python-version ./
RUN uv sync --no-dev --frozen --no-install-project

COPY app/ ./app/
RUN uv sync --no-dev --frozen
ENV PATH="/app/.venv/bin:$PATH"

# Data dir for SQLite DB, workspace, logs, mcp_servers.json and an optional .env
ENV ANOTHERBOT_HOME=/data
VOLUME /data

# Non-secret runtime config
ENV LLM_BASE_URL=""
ENV LLM_MODEL=""
ENV TELEGRAM_ALLOW_FROM=""
ENV DISCORD_ALLOW_FROM=""
ENV TZ=UTC

# Web channel — bind to all interfaces inside the container so Docker
# port mapping (-p 8765:8765) works. Without this the server listens on
# 127.0.0.1 only and is unreachable from outside the container.
ENV WEBSOCKET_HOST=0.0.0.0
ENV WEBSOCKET_PORT=8765

# Secrets — pass at runtime only, never bake into the image:
# docker run -d \
#  -e LLM_API_KEY=sk-... \
#  -e DISCORD_BOT_TOKEN=your-discord-token \
#  -e DISCORD_ALLOW_FROM=123456789 \
#  -p 8765:8765 \
#  -v ./anotherbot-data:/data \
#   or: docker run --env-file .env

EXPOSE 8765

CMD ["anotherbot", "background"]
