#!/bin/sh
# Applies infra/postgres/migrations/*.sql in order, once each. Connection comes from PG* env vars.
set -eu

psql -v ON_ERROR_STOP=1 -q -c "create table if not exists schema_migrations (
    version text primary key, applied_at timestamptz not null default now())"

for f in /migrations/migrations/*.sql; do
    v=$(basename "$f")
    if [ -n "$(psql -tA -c "select 1 from schema_migrations where version = '$v'")" ]; then
        echo "skip    $v"
        continue
    fi
    echo "apply   $v"
    { cat "$f"; printf '\ninsert into schema_migrations (version) values (%s);\n' "'$v'"; } |
        psql -v ON_ERROR_STOP=1 -q --single-transaction \
            -v monitoring_password="${MONITORING_PASSWORD:?MONITORING_PASSWORD is not set}" \
            -v app_password="${APP_DB_PASSWORD:?APP_DB_PASSWORD is not set}" -f -
done
echo "migrations done"
