#!/bin/sh
# ops-db entrypoint wrapper: renders pg_hba.conf from OPS_SUBNET, then the official entrypoint.
set -eu
: "${OPS_SUBNET:?}"
mkdir -p /etc/postgresql
sed -e "s|@OPS_SUBNET@|$OPS_SUBNET|g" /ops-db/pg_hba.conf.tmpl > /etc/postgresql/pg_hba.conf
chmod 0644 /etc/postgresql/pg_hba.conf
exec docker-entrypoint.sh "$@" -c hba_file=/etc/postgresql/pg_hba.conf
