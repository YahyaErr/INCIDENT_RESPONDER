# The responder: the agent's orchestrator (agent/, Phase 5) plus the human toolbox (q, logs,
# changes, alerts, db, act). Non-root, read-only filesystem, no shell for the agent: the model only
# ever calls the read tools and proposes executor actions (compose: docker-compose.responder.yml).
FROM python:3.12.16-alpine3.24 AS builder
COPY --from=ghcr.io/astral-sh/uv:0.13.13 /uv /usr/local/bin/uv
ENV UV_COMPILE_BYTECODE=1 UV_LINK_MODE=copy UV_PYTHON_DOWNLOADS=never
WORKDIR /app
COPY pyproject.toml uv.lock ./
COPY services/common ./services/common
COPY agent ./agent
RUN --mount=type=cache,target=/root/.cache/uv \
    uv sync --frozen --no-dev --no-editable --package agent

FROM python:3.12.16-alpine3.24
ARG SERVICE_VERSION=dev
ENV SERVICE_NAME=agent \
    SERVICE_VERSION=${SERVICE_VERSION} \
    PATH="/app/.venv/bin:$PATH" \
    PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1
COPY --from=builder /app/.venv /app/.venv
COPY responder/tools.py /usr/local/lib/responder/tools.py
RUN adduser -D -H -u 10002 -s /bin/sh responder \
    && chmod 0755 /usr/local/lib/responder/tools.py \
    && for cmd in q logs changes alerts db act; do \
         ln -s /usr/local/lib/responder/tools.py "/usr/local/bin/$cmd"; \
       done
USER 10002:10002
WORKDIR /tmp
EXPOSE 8000 9000
CMD ["uvicorn", "agent.main:app", "--host", "0.0.0.0", "--port", "8000", "--no-access-log", "--workers", "1"]
