#!/bin/sh
# Postgres entrypoint wrapper: renders pg_hba.conf from the template and the subnets in the
# environment, then runs the official entrypoint with hba_file pointing at it.
set -eu
: "${BACKEND_SUBNET:?}" "${DEPLOY_DB_SUBNET:?}" "${INSPECT_DB_SUBNET:?}" "${EXECUTOR_DB_SUBNET:?}"
: "${POSTGRES_USER:?}" "${POSTGRES_DB:?}"
mkdir -p /etc/postgresql
sed -e "s|@BACKEND_SUBNET@|$BACKEND_SUBNET|g" \
    -e "s|@DEPLOY_DB_SUBNET@|$DEPLOY_DB_SUBNET|g" \
    -e "s|@INSPECT_DB_SUBNET@|$INSPECT_DB_SUBNET|g" \
    -e "s|@EXECUTOR_DB_SUBNET@|$EXECUTOR_DB_SUBNET|g" \
    -e "s|@ADMIN@|$POSTGRES_USER|g" \
    -e "s|@DB@|$POSTGRES_DB|g" \
    /hba/pg_hba.conf.tmpl > /etc/postgresql/pg_hba.conf
chmod 0644 /etc/postgresql/pg_hba.conf
exec docker-entrypoint.sh "$@" -c hba_file=/etc/postgresql/pg_hba.conf
