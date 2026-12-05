#!/usr/bin/env bash
# Idempotent: loads infra/postgres/seed.sql (200 products with stock).
# Env: COMPOSE  compose command incl. flags (default: "docker compose")
set -euo pipefail
cd "$(dirname "$0")/.."
COMPOSE="${COMPOSE:-docker compose}"
# shellcheck disable=SC2086
$COMPOSE exec -T postgres sh -c 'psql -v ON_ERROR_STOP=1 -q -U "$POSTGRES_USER" -d "$POSTGRES_DB"' \
    < infra/postgres/seed.sql
echo "Seed applied."
