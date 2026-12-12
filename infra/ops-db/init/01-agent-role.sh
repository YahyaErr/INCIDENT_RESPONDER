#!/bin/sh
# First start only (empty volume): the agent's role owns database ops. Not a superuser.
set -eu
: "${AGENT_DB_PASSWORD:?}"
psql -v ON_ERROR_STOP=1 -v pw="$AGENT_DB_PASSWORD" --username "$POSTGRES_USER" --dbname postgres <<'SQL'
create role agent login password :'pw' connection limit 20;
create database ops owner agent;
revoke all on database ops from public;
SQL
