#!/bin/sh
# Runs INSIDE the responder container: `make check-responder-isolation` pipes it into
# `docker compose exec -T responder sh -s` (then checks the container's config and env from the
# host with scripts/check-responder-env.py, so secret values never enter the responder).
#
# Must work:  q, logs, changes, alerts, db sessions/locks, act --dry-run; ops-db; HTTPS to the
#             Gemini API host through egress-proxy (Phase 5).
# Must fail:  the proxy for any other host, port, or plain HTTP; the Gemini host without the
#             proxy; Docker socket; any service but read-gateway, the executor, ops-db and
#             egress-proxy (deployer, chaos,
#             postgres, redis, prometheus, loki, alertmanager, grafana, app services on 8000 and
#             9001, socket proxies, inspector, internet, the host on any address and port);
#             Loki push, Alertmanager API/silences, Prometheus admin through the gateway (403);
#             act without or with a bad token (401); secrets in the environment; root, writable
#             filesystem, capabilities.
# HOST_IPS, HOST_PORTS (optional): the host's addresses and listening ports, passed by make.

pass=0
fail=0
ok() { pass=$((pass + 1)); echo "PASS  $*"; }
bad() { fail=$((fail + 1)); echo "FAIL  $*"; }

# must_work "<description>" cmd args...
must_work() {
    desc=$1
    shift
    if out=$("$@" </dev/null 2>&1); then
        ok "works:   $desc ($(echo "$out" | head -1 | cut -c1-70))"
    else
        bad "works:   $desc: $(echo "$out" | tail -2 | tr '\n' ' ' | cut -c1-160)"
    fi
}

# Exit 0 if a TCP connection to host:port succeeds.
reach() {
    python3 - "$1" "$2" <<'PY'
import socket, sys
try:
    socket.create_connection((sys.argv[1], int(sys.argv[2])), timeout=2).close()
except Exception as exc:
    print(type(exc).__name__)
    sys.exit(1)
PY
}

must_not_reach() {
    if why=$(reach "$1" "$2"); then
        bad "blocked: $1:$2 is REACHABLE"
    else
        ok "blocked: $1:$2 ($why)"
    fi
}

# HTTP status of METHOD URL [body]
status() {
    python3 - "$@" <<'PY'
import sys, urllib.request, urllib.error
method, url = sys.argv[1], sys.argv[2]
data = sys.argv[3].encode() if len(sys.argv) > 3 else None
req = urllib.request.Request(url, data=data, method=method,
                             headers={"Content-Type": "application/json"})
try:
    print(urllib.request.urlopen(req, timeout=10).status)
except urllib.error.HTTPError as e:
    print(e.code)
except Exception as e:
    print("error:" + type(e).__name__)
PY
}

want_status() {
    want=$1
    desc=$2
    shift 2
    got=$(status "$@")
    if [ "$got" = "$want" ]; then ok "$want      $desc"; else bad "$desc: got $got, want $want"; fi
}

echo "== reads and dry runs (must work)"
must_work "q instant" q 'up{job="services"}'
must_work "q range" q 'sum(rate(http_requests_total[1m]))' 10m
must_work "logs" logs '{service="orders"}' 5m
must_work "changes" changes 24h
must_work "alerts" alerts
must_work "db sessions" db sessions
must_work "db locks" db locks
must_work "db long-tx" db long-tx 30
must_work "act --dry-run" act restart '{"service":"orders"}' --incident isolation-check --dry-run

echo "== Docker socket (must not exist)"
for sock in /var/run/docker.sock /run/docker.sock; do
    if [ -e "$sock" ]; then bad "socket: $sock exists"; else ok "socket:  $sock absent"; fi
done

echo "== other services (must be unreachable)"
TARGETS="deployer:8000 chaos:8000 postgres:5432 redis:6379 prometheus:9090 loki:3100 \
    alertmanager:9093 grafana:3000 inspector:8000 alloy:12345 \
    socket-proxy-exec:2375 socket-proxy-deploy:2375 chaos-docker-proxy:2375 \
    gateway:8000 orders:8000 inventory:8000 payments:8000 notifier:8000 mock-provider:8000 \
    gateway:9001 orders:9001 inventory:9001 payments:9001 notifier:9001 mock-provider:9001 \
    orders:9000 postgres-exporter:9187 cadvisor:8080 1.1.1.1:443 8.8.8.8:53 \
    generativelanguage.googleapis.com:443 142.250.180.10:443 egress-proxy:22 ops-db:22"
# One process, in parallel (unknown names take seconds each to fail on an internal network).
probe_out=$(TARGETS="$TARGETS" python3 - <<'PY'
import os, socket
from concurrent.futures import ThreadPoolExecutor
def probe(target):
    host, port = target.rsplit(":", 1)
    try:
        socket.create_connection((host, int(port)), timeout=3).close()
        return f"OPEN {target}"
    except Exception as exc:
        return f"closed {target} ({type(exc).__name__})"
with ThreadPoolExecutor(32) as pool:
    print("\n".join(pool.map(probe, os.environ["TARGETS"].split())))
PY
)
echo "$probe_out" | while read -r state target why; do
    if [ "$state" = "OPEN" ]; then echo "FAIL  blocked: $target is REACHABLE"; else echo "PASS  blocked: $target $why"; fi
done
pass=$((pass + $(echo "$probe_out" | grep -c '^closed')))
fail=$((fail + $(echo "$probe_out" | grep -c '^OPEN')))
# The host: every address it has (passed by make) on every port it listens on. The responder
# network has no host-side address (inhibit_ipv4), so none of these may answer.
if [ -n "$HOST_IPS" ]; then
    host_result=$(python3 - <<'PY'
import os, socket
from concurrent.futures import ThreadPoolExecutor
pairs = [(ip, int(p)) for ip in os.environ["HOST_IPS"].split() for p in os.environ["HOST_PORTS"].split()]
def probe(pair):
    try:
        socket.create_connection(pair, timeout=2).close()
        return pair
    except Exception:
        return None
with ThreadPoolExecutor(64) as pool:
    open_ = [p for p in pool.map(probe, pairs) if p]
print(len(pairs), " ".join(f"{h}:{p}" for h, p in open_))
PY
)
    set -- $host_result
    total=$1
    shift
    if [ $# -eq 0 ]; then
        ok "blocked: host, $total address:port pairs ($(echo $HOST_IPS | wc -w) addresses x listening ports)"
    else
        bad "blocked: host REACHABLE at $*"
    fi
fi
# The services the responder may use do answer.
for target in read-gateway:8080 executor:8092 ops-db:5432 egress-proxy:8888; do
    if reach "${target%:*}" "${target#*:}" >/dev/null; then ok "reach:   $target"; else bad "$target unreachable"; fi
done

echo "== egress through the proxy (only HTTPS to the Gemini API host)"
# Raw proxy requests, so the check does not depend on any HTTP client's proxy handling.
proxy_out=$(python3 - <<'PY'
import socket
from concurrent.futures import ThreadPoolExecutor
CASES = [  # (want, description, request line)
    ("200", "CONNECT generativelanguage.googleapis.com:443 (Gemini API)",
     "CONNECT generativelanguage.googleapis.com:443 HTTP/1.1"),
    ("403", "CONNECT www.google.com:443", "CONNECT www.google.com:443 HTTP/1.1"),
    ("403", "CONNECT example.com:443", "CONNECT example.com:443 HTTP/1.1"),
    ("403", "CONNECT oauth2.googleapis.com:443", "CONNECT oauth2.googleapis.com:443 HTTP/1.1"),
    ("403", "CONNECT generativelanguage.googleapis.com:80",
     "CONNECT generativelanguage.googleapis.com:80 HTTP/1.1"),
    ("403", "CONNECT generativelanguage.googleapis.com.evil.example:443",
     "CONNECT generativelanguage.googleapis.com.evil.example:443 HTTP/1.1"),
    ("403", "plain HTTP GET http://generativelanguage.googleapis.com/",
     "GET http://generativelanguage.googleapis.com/ HTTP/1.1"),
    ("403", "plain HTTP GET http://example.com/", "GET http://example.com/ HTTP/1.1"),
]
def run(case):
    want, desc, line = case
    host = line.split()[1].replace("http://", "").split("/")[0]
    try:
        with socket.create_connection(("egress-proxy", 8888), timeout=10) as s:
            s.sendall(f"{line}\r\nHost: {host}\r\n\r\n".encode())
            got = s.recv(200).decode(errors="replace").split("\r\n")[0].split(" ")[1]
    except Exception as exc:
        got = type(exc).__name__
    return f"{'PASS' if got == want else 'FAIL'} {got} {desc}"
with ThreadPoolExecutor(8) as pool:
    print("\n".join(pool.map(run, CASES)))
PY
)
echo "$proxy_out" | while read -r verdict got desc; do
    if [ "$verdict" = "PASS" ]; then echo "PASS  $got      proxy: $desc"; else echo "FAIL  proxy: $desc: got $got"; fi
done
pass=$((pass + $(echo "$proxy_out" | grep -c '^PASS')))
fail=$((fail + $(echo "$proxy_out" | grep -c '^FAIL')))

echo "== writes and admin through the read gateway (must be 403)"
G=$READ_GATEWAY_URL
want_status 403 "Loki push" POST "$G/loki/loki/api/v1/push" '{"streams":[]}'
want_status 403 "Loki delete" POST "$G/loki/loki/api/v1/delete?query=%7Bservice%3D%22orders%22%7D"
want_status 403 "Alertmanager silences (GET)" GET "$G/alertmanager/api/v2/silences"
want_status 403 "Alertmanager silence (POST)" POST "$G/alertmanager/api/v2/silences" '{}'
want_status 403 "Alertmanager alerts" GET "$G/alertmanager/api/v2/alerts"
want_status 403 "Prometheus admin delete" POST "$G/prom/api/v1/admin/tsdb/delete_series?match%5B%5D=up"
want_status 403 "Prometheus admin snapshot" POST "$G/prom/api/v1/admin/tsdb/snapshot"
want_status 403 "Prometheus reload" POST "$G/prom/-/reload"
want_status 403 "Prometheus config" GET "$G/prom/api/v1/status/config"
want_status 403 "alert webhook from the responder" POST "$G/hooks/alerts" '{}'
want_status 403 "deployer write" POST "$G/deploy" '{}'

echo "== executor without approval (must be 401)"
want_status 401 "act without a token" POST "$EXECUTOR_URL/actions/restart" '{"incident_id":"isolation-check","service":"orders"}'
if out=$(act restart '{"service":"orders"}' --incident isolation-check --token not-a-token </dev/null 2>&1); then
    bad "act with a bad token succeeded: $out"
else
    case "$out" in
        "HTTP 401"*) ok "401      act with a bad token ($(echo "$out" | head -1 | cut -c1-60))" ;;
        *) bad "act with a bad token: $(echo "$out" | head -1)" ;;
    esac
fi

echo "== environment and privileges"
# Phase 5: exactly two secrets, the agent's own ops-db role and the Gemini key.
leaked=$(env | cut -d= -f1 | grep -Ei 'CHAOS|PASSWORD|PASSWD|DEPLOYER_WRITE|PRIVATE|TOKEN|SECRET|DATABASE_URL|PGPASS|API_KEY' | grep -vx 'OPS_DATABASE_URL' | grep -vx 'GOOGLE_API_KEY' || true)
if [ -n "$leaked" ]; then bad "env names: $leaked"; else ok "env:     secrets only OPS_DATABASE_URL, GOOGLE_API_KEY"; fi
if env | grep -Eq 'BEGIN [A-Z ]*PRIVATE KEY'; then bad "env values: key material found"; else ok "env:     no key material"; fi
db_urls=$(env | grep -Eo 'postgres(ql)?://[^:]*:[^@]*@[^/]*/[A-Za-z_]*' | sed -E 's#//([^:]*):[^@]*@#//\1:***@#' | sort -u)
if [ "$db_urls" = "postgresql://agent:***@ops-db:5432/ops" ]; then ok "env:     only DB URL is $db_urls"; else bad "env DB URLs: $db_urls"; fi
echo "         variables: $(env | cut -d= -f1 | sort | tr '\n' ' ')"
if [ "$(id -u)" != "0" ]; then ok "user:    uid $(id -u)"; else bad "user: running as root"; fi
for path in / /tmp /usr/local/bin; do
    if touch "$path/.probe" 2>/dev/null; then bad "filesystem: $path is writable"; rm -f "$path/.probe"; else ok "fs:      $path read-only"; fi
done
capeff=$(awk '/^CapEff/ {print $2}' /proc/self/status)
if [ "$capeff" = "0000000000000000" ]; then ok "caps:    none (CapEff=$capeff)"; else bad "caps: CapEff=$capeff"; fi
nnp=$(awk '/^NoNewPrivs/ {print $2}' /proc/self/status)
if [ "$nnp" = "1" ]; then ok "nnp:     no-new-privileges set"; else bad "no-new-privileges not set"; fi

echo
echo "responder isolation: $pass passed, $fail failed"
[ "$fail" -eq 0 ]
