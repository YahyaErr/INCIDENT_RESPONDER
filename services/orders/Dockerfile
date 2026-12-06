FROM python:3.12.16-slim-trixie AS builder
COPY --from=ghcr.io/astral-sh/uv:0.13.13 /uv /usr/local/bin/uv
ENV UV_COMPILE_BYTECODE=1 UV_LINK_MODE=copy UV_PYTHON_DOWNLOADS=never
WORKDIR /app
COPY pyproject.toml uv.lock ./
COPY services ./services
RUN --mount=type=cache,target=/root/.cache/uv \
    uv sync --frozen --no-dev --no-editable --package orders

FROM python:3.12.16-slim-trixie
ARG SERVICE_VERSION=dev
ENV SERVICE_NAME=orders \
    SERVICE_VERSION=${SERVICE_VERSION} \
    PATH="/app/.venv/bin:$PATH" \
    PYTHONUNBUFFERED=1
RUN useradd --system --uid 10001 --no-create-home app
COPY --from=builder /app/.venv /app/.venv
# Release migrations; the deployer applies new ones when this image is deployed.
COPY services/orders/migrations /app/migrations
USER 10001:10001
EXPOSE 8000 9000
CMD ["uvicorn", "orders.main:app", "--host", "0.0.0.0", "--port", "8000", "--no-access-log"]
