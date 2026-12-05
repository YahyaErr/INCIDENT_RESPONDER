#!/usr/bin/env bash
# Wait until every container of the compose project is running and healthy.
# Usage: scripts/wait-healthy.sh [timeout_seconds]   (default 90)
# Env:   COMPOSE  compose command incl. flags (default: "docker compose")
set -euo pipefail

TIMEOUT="${1:-90}"
COMPOSE="${COMPOSE:-docker compose}"
deadline=$((SECONDS + TIMEOUT))
pending=""

while :; do
	# shellcheck disable=SC2086
	ids=$($COMPOSE ps -a -q)
	if [ -z "$ids" ]; then
		echo "ERROR: no containers are running. Did 'make up' fail?" >&2
		exit 1
	fi

	pending=""
	for id in $ids; do
		name=$(docker inspect --format '{{.Name}}' "$id")
		state=$(docker inspect --format '{{.State.Status}}' "$id")
		health=$(docker inspect --format '{{if .State.Health}}{{.State.Health.Status}}{{else}}none{{end}}' "$id")
		if [ "$state" = "exited" ] && [ "$(docker inspect --format '{{.State.ExitCode}}' "$id")" = "0" ]; then
			continue # one-off job (e.g. migrate) finished successfully
		fi
		if [ "$health" = "unhealthy" ] || [ "$state" = "exited" ] || [ "$state" = "dead" ]; then
			echo "ERROR: ${name#/} is $state/$health. Inspect with: make logs s=${name#/}" >&2
			exit 1
		fi
		# Containers without a healthcheck count as ready once running.
		if [ "$state" != "running" ] || { [ "$health" != "healthy" ] && [ "$health" != "none" ]; }; then
			pending="$pending ${name#/}($state/$health)"
		fi
	done

	if [ -z "$pending" ]; then
		echo "All containers healthy."
		exit 0
	fi
	if [ "$SECONDS" -ge "$deadline" ]; then
		echo "ERROR: timed out after ${TIMEOUT}s waiting for:$pending" >&2
		exit 1
	fi
	sleep 2
done
