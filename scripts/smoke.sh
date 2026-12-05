#!/usr/bin/env bash
# End-to-end smoke test through the gateway. Needs curl and python3 on the host.
# Env: GATEWAY_PORT (default 8080), COMPOSE (default "docker compose")
set -uo pipefail
cd "$(dirname "$0")/.."
BASE="http://127.0.0.1:${GATEWAY_PORT:-8080}"
COMPOSE="${COMPOSE:-docker compose}"
PRODUCT=1
QTY=2
failed=0

pass() { echo "PASS  $1"; }
fail() { echo "FAIL  $1"; failed=1; }
jget() { python3 -c "import sys,json; print(json.load(sys.stdin)$1)"; }

before=$(curl -fsS "$BASE/api/stock/$PRODUCT" | jget "['quantity']") || { fail "GET stock (is the stack up?)"; exit 1; }
pass "stock before: $before"

resp=$(curl -fsS -X POST "$BASE/api/orders" -H 'Content-Type: application/json' \
    -d "{\"customer_id\": 1, \"product_id\": $PRODUCT, \"qty\": $QTY}") || { fail "POST /api/orders"; exit 1; }
order_id=$(echo "$resp" | jget "['id']")
status=$(echo "$resp" | jget "['status']")
[ "$status" = "paid" ] && pass "order $order_id created and paid" || fail "order $order_id status is '$status', expected 'paid'"

status=$(curl -fsS "$BASE/api/orders/$order_id" | jget "['status']")
[ "$status" = "paid" ] && pass "GET order $order_id is paid" || fail "GET order status is '$status', expected 'paid'"

after=$(curl -fsS "$BASE/api/stock/$PRODUCT" | jget "['quantity']")
[ "$after" = "$((before - QTY))" ] && pass "stock went down: $before -> $after" || fail "stock is $after, expected $((before - QTY))"

found=0
for _ in $(seq 1 10); do
    # shellcheck disable=SC2086
    n=$($COMPOSE exec -T postgres sh -c "psql -tA -U \"\$POSTGRES_USER\" -d \"\$POSTGRES_DB\" -c \"select count(*) from notifications where order_id = $order_id\"" 2>/dev/null | tr -d '[:space:]')
    if [ "${n:-0}" -ge 1 ] 2>/dev/null; then found=1; break; fi
    sleep 0.5
done
[ "$found" = 1 ] && pass "notification row for order $order_id" || fail "no notification row for order $order_id within 5s"

[ "$failed" = 0 ] && echo "SMOKE OK" || echo "SMOKE FAILED"
exit "$failed"
