# Multi-stage distroless non-root image for conversation-gateway (Python 3.13 + uv workspace + Lit widget).
# Build from the repository root:
#   docker build -f services/conversation_gateway/Dockerfile -t conversation-gateway .

FROM node:22-alpine@sha256:1314fb30ec37592d5845e5a160d522c0e680972aa534549940b8d73bde88481a AS widget-builder

WORKDIR /widget

COPY web/chat-widget/package.json web/chat-widget/package-lock.json ./
RUN npm ci

COPY web/chat-widget/tsconfig.json web/chat-widget/vite.config.ts ./
COPY web/chat-widget/index.html web/chat-widget/embed-test.html ./
COPY web/chat-widget/demo.css web/chat-widget/embed-test.css ./
COPY web/chat-widget/src ./src
RUN npm run build && rm -f /widget/dist/*.map


FROM debian:trixie-slim@sha256:8aa5a7bf5a1955bddbe7d74fcdd0b91ab30e74362a8b73af672b0481b35b44a0 AS builder

ENV DEBIAN_FRONTEND=noninteractive

RUN apt-get update && \
    apt-get install -y --no-install-recommends python3 ca-certificates && \
    rm -rf /var/lib/apt/lists/*

COPY --from=ghcr.io/astral-sh/uv:0.6.14@sha256:3362a526af7eca2fcd8604e6a07e873fb6e4286d8837cb753503558ce1213664 /uv /bin/uv

WORKDIR /app

ENV UV_COMPILE_BYTECODE=1 \
    UV_LINK_MODE=copy \
    UV_PYTHON_DOWNLOADS=never

# Build venv directly against Debian 13's /usr/bin/python3 (3.13), matching
# gcr.io/distroless/python3-debian13:nonroot's exact interpreter path and ABI.
RUN uv venv /app/.venv --python /usr/bin/python3

# Copy workspace metadata and lockfile first for optimal layer caching
COPY pyproject.toml uv.lock ./
COPY packages/riverbend_contracts/pyproject.toml packages/riverbend_contracts/
COPY packages/riverbend_agent/pyproject.toml packages/riverbend_agent/
COPY services/scheduling_api/pyproject.toml services/scheduling_api/
COPY services/conversation_gateway/pyproject.toml services/conversation_gateway/

# Copy only packages/services needed by conversation-gateway plus immutable seed catalog
COPY packages/riverbend_contracts/src packages/riverbend_contracts/src
COPY packages/riverbend_agent/src packages/riverbend_agent/src
COPY services/conversation_gateway/src services/conversation_gateway/src
COPY services/conversation_gateway/alembic services/conversation_gateway/alembic
COPY services/conversation_gateway/alembic.ini services/conversation_gateway/alembic.ini
COPY config/seed/riverbend-seed-data.json config/seed/riverbend-seed-data.json

# Create minimal stub src dir for unrelated workspace member so uv workspace sync succeeds
RUN mkdir -p services/scheduling_api/src/scheduling_api && \
    touch services/scheduling_api/src/scheduling_api/__init__.py

# Install non-editable wheels into /app/.venv so the runtime stage needs only /app/.venv
RUN uv sync --locked --no-dev --no-editable --no-cache \
    --package conversation-gateway --python /app/.venv/bin/python


FROM gcr.io/distroless/python3-debian13:nonroot@sha256:72de1dda9d4c52c370e2ef2d93c28e3e1a8193c92058b7dfa42bace38a83d114 AS runtime

WORKDIR /app

COPY --from=builder --chown=nonroot:nonroot /app/.venv /app/.venv
COPY --from=builder --chown=nonroot:nonroot /app/config/seed/riverbend-seed-data.json /app/config/seed/riverbend-seed-data.json
COPY --from=builder --chown=nonroot:nonroot /app/services/conversation_gateway/alembic /app/services/conversation_gateway/alembic
COPY --from=builder --chown=nonroot:nonroot /app/services/conversation_gateway/alembic.ini /app/services/conversation_gateway/alembic.ini
COPY --from=widget-builder --chown=nonroot:nonroot /widget/dist /app/widget-dist

ENV PATH="/app/.venv/bin:$PATH" \
    PYTHONUNBUFFERED=1 \
    SEED_DATA_PATH="/app/config/seed/riverbend-seed-data.json" \
    WIDGET_DIST_DIR="/app/widget-dist" \
    ADK_CAPTURE_MESSAGE_CONTENT_IN_SPANS=false \
    OTEL_INSTRUMENTATION_GENAI_CAPTURE_MESSAGE_CONTENT=NO_CONTENT \
    PORT=8080

EXPOSE 8080

USER nonroot:nonroot

ENTRYPOINT ["/app/.venv/bin/python", "-m", "conversation_gateway.main"]

