FROM python:3.12.16-slim-trixie AS builder
COPY --from=ghcr.io/astral-sh/uv:0.13.13 /uv /usr/local/bin/uv
ENV UV_COMPILE_BYTECODE=1 UV_LINK_MODE=copy UV_PYTHON_DOWNLOADS=never
WORKDIR /app
COPY pyproject.toml uv.lock ./
COPY chaos ./chaos
RUN --mount=type=cache,target=/root/.cache/uv \
    uv sync --frozen --no-dev --no-editable --package chaos

FROM python:3.12.16-slim-trixie
ENV PATH="/app/.venv/bin:$PATH" \
    PYTHONUNBUFFERED=1
RUN useradd --system --uid 10001 --no-create-home app \
    && mkdir /data && chown 10001:10001 /data
COPY --from=builder /app/.venv /app/.venv
COPY chaos/scenarios /app/scenarios
USER 10001:10001
EXPOSE 8000
CMD ["uvicorn", "chaos.main:app", "--host", "0.0.0.0", "--port", "8000", "--no-access-log"]
