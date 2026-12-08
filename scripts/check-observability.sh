#!/usr/bin/env bash
# Verifies the observability stack end to end. Needs curl and python3 on the host.
#  1. every Prometheus target is up
#  2. build_info exists for every service
#  3. Loki has recent logs for every service
#  4. one request through the gateway is found by trace_id in gateway, orders, inventory, payments
set -uo pipefail
cd "$(dirname "$0")/.."
set -a; . ./.env; . ./secrets/host.env; set +a
PROM="http://127.0.0.1:${PROMETHEUS_PORT:-9090}"
GRAFANA="http://127.0.0.1:${GRAFANA_PORT:-3000}"
GATEWAY="http://127.0.0.1:${GATEWAY_PORT:-8080}"
AUTH="admin:${GRAFANA_ADMIN_PASSWORD}"
SERVICES="gateway orders inventory payments notifier mock-provider"
failed=0
pass() { echo "PASS  $1"; }
fail() { echo "FAIL  $1"; failed=1; }

prom_query() { curl -fsS --get "$PROM/api/v1/query" --data-urlencode "query=$1"; }
loki_query() { # instant LogQL metric query through Grafana's datasource proxy
    curl -fsS -u "$AUTH" --get "$GRAFANA/api/datasources/proxy/uid/loki/loki/api/v1/query" \
        --data-urlencode "query=$1"
}
# Prints "label_value value" per result series.
results() { python3 -c "import sys,json; [print(r['metric'].get('$1',''), r['value'][1]) for r in json.load(sys.stdin)['data']['result']]"; }

# 1. targets
down=$(curl -fsS "$PROM/api/v1/targets" | python3 -c "import sys,json; print(' '.join(t['labels']['job']+'/'+t['labels'].get('service',t['labels']['instance']) for t in json.load(sys.stdin)['data']['activeTargets'] if t['health']!='up'))") \
    || { fail "Prometheus API unreachable"; exit 1; }
[ -z "$down" ] && pass "all Prometheus targets up" || fail "targets not up: $down"

# 2. build_info
have=$(prom_query 'build_info' | results service | awk '{print $1}' | sort | tr '\n' ' ')
for s in $SERVICES; do
    echo "$have" | grep -qw -- "$s" && pass "build_info{service=$s}" || fail "no build_info for $s"
done

# 4 (first, so step 3 also sees fresh logs from every service): trace one order.
trace_id=$(curl -fsS -D - -o /dev/null -X POST "$GATEWAY/api/orders" -H 'Content-Type: application/json' \
    -d '{"customer_id": 1, "product_id": 7, "qty": 1}' | tr -d '\r' | awk 'tolower($1)=="x-request-id:" {print $2}')
[ -n "$trace_id" ] && pass "gateway returned X-Request-ID $trace_id" || fail "no X-Request-ID on gateway response"

# 3. recent logs per service (poll: Alloy ships within a few seconds)
for s in $SERVICES; do
    ok=0
    for _ in $(seq 1 15); do
        n=$(loki_query "sum(count_over_time({service=\"$s\"}[15m]))" | results x | awk '{print $NF}')
        if [ -n "$n" ] && [ "${n%.*}" -gt 0 ]; then ok=1; break; fi
        sleep 2
    done
    [ "$ok" = 1 ] && pass "Loki has recent logs for $s ($n lines/15m)" || fail "no recent Loki logs for $s"
done

# 4. trace across services
if [ -n "$trace_id" ]; then
    for _ in $(seq 1 15); do
        found=$(loki_query "sum by (service) (count_over_time({service=~\"gateway|orders|inventory|payments\"} | trace_id=\"$trace_id\" [15m]))" | results service | awk '{print $1}' | sort | tr '\n' ' ')
        [ "$(echo "$found" | wc -w)" -ge 4 ] && break
        sleep 2
    done
    for s in gateway orders inventory payments; do
        echo "$found" | grep -qw "$s" && pass "trace $trace_id found in $s logs" || fail "trace $trace_id missing from $s logs"
    done
fi

[ "$failed" = 0 ] && echo "CHECK-OBS OK" || echo "CHECK-OBS FAILED"
exit "$failed"
