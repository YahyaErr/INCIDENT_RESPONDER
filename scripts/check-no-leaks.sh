#!/usr/bin/env bash
# No-leak check (CLAUDE.md "No-leak rule"): everything the agent will see must look like a real
# production incident. Searches Loki (all logs in the window), Prometheus (metric names and
# every label value), the deployer API (change history), catalog/ (plus docs/metrics.md) and
# the agent's tool code, prompts and recorded tool fixtures for words that would give the
# answer away. Exit 1 on any finding.
#   LEAK_WINDOW=24h ./scripts/check-no-leaks.sh
set -euo pipefail
cd "$(dirname "$0")/.."
set -a; . ./.env; . ./secrets/host.env; set +a

export LEAK_WINDOW="${LEAK_WINDOW:-24h}"
exec python3 - <<'PY'
import base64, gzip, json, os, re, sys, time, urllib.parse, urllib.request
from pathlib import Path

ids = sorted(p.name.split("-")[0] for p in Path("chaos/scenarios").glob("S*.yaml"))
WORDS = [
    # at a word start: "default" is fine, "faulty", "injected", "scenarios" are not
    r"\bchaos", r"\bfault", r"\binject", r"\bscenario",
    # fault flags and their parameters
    "leak_memory", "leak_conn_on_error", "block_event_loop", "stuck_consumer", "poison_job_crash",
    "bytes_per_request", "ms_per_request",
    # the control port and its endpoints
    r":9001\b", r"/flags\b", r"/admin/config", r"control[_-]token",
]
PATTERN = re.compile("|".join(WORDS), re.I)
ID_PATTERN = re.compile(r"\b(" + "|".join(ids) + r")\b") if ids else None
# Real metric vocabulary that contains a word above (kernel page faults).
ALLOW = re.compile(r"pg(maj)?fault|page_?faults?", re.I)
# Prometheus' own UI/API routes (label `handler` of prometheus_http_* metrics). Our services
# label routes with `route`, so a service endpoint would still be caught.
PROM_HANDLERS = {"/flags", "/api/v1/status/flags"}
PROM = f"http://127.0.0.1:{os.environ.get('PROMETHEUS_PORT', '9090')}"
DEPLOYER = f"http://127.0.0.1:{os.environ.get('DEPLOYER_PORT', '8091')}"
WINDOW = os.environ["LEAK_WINDOW"]
findings: list[str] = []


def hits(text: str) -> list[str]:
    text = ALLOW.sub("", text)
    out = [m.group(0) for m in PATTERN.finditer(text)]
    if ID_PATTERN:
        out += [m.group(0) for m in ID_PATTERN.finditer(text)]
    return out


def get(url: str):
    with urllib.request.urlopen(url, timeout=30) as r:
        return json.loads(r.read())


def report(source: str, where: str, text: str) -> None:
    found = hits(text)
    if found:
        findings.append(f"{source}: {where}: {sorted(set(found))} in {text[:200]!r}")


# 1. Prometheus: metric names and every value of every label.
labels = get(f"{PROM}/api/v1/labels")["data"]
names = get(f"{PROM}/api/v1/label/__name__/values")["data"]
values = 0
for name in names:
    report("prometheus", "metric name", name)
for label in labels:
    if label != "__name__":
        report("prometheus", f"label {label!r}", label)
    for value in get(f"{PROM}/api/v1/label/{urllib.parse.quote(label)}/values")["data"]:
        values += 1
        if label == "handler" and value in PROM_HANDLERS:
            continue
        report("prometheus", f"label {label}", value)
print(f"prometheus: {len(names)} metric names, {len(labels)} labels, {values} label values")

# 2. Loki: every log line of every service in the window, filtered server-side.
units = {"m": 60, "h": 3600, "d": 86400}
seconds = int(WINDOW[:-1]) * units[WINDOW[-1]]
end = time.time_ns()
start = end - seconds * 10**9
# Server-side prefilters Loki can run fast (literal alternatives, no \b); report() then applies
# the exact patterns. "fault" is separate so the many lines containing "default" are skipped.
LITERALS = ["chaos", "inject", "scenario", "leak_memory", "leak_conn_on_error", "block_event_loop",
            "stuck_consumer", "poison_job_crash", "bytes_per_request", "ms_per_request", ":9001",
            "/flags", "/admin/config", "control_token", "control-token"]
queries = [
    '{service=~".+"} |~ `(?i)(' + "|".join(re.escape(w) for w in LITERALS) + ")`",
    '{service=~".+"} |~ `(?i)fault` !~ `(?i)default`',
]
if ids:
    queries.append('{service=~".+"} |~ `(' + "|".join(ids) + ")`")
GRAFANA = f"http://127.0.0.1:{os.environ.get('GRAFANA_PORT', '3000')}"
LOKI = f"{GRAFANA}/api/datasources/proxy/uid/loki/loki/api/v1"
auth = base64.b64encode(f"admin:{os.environ['GRAFANA_ADMIN_PASSWORD']}".encode()).decode()


def loki(path: str, params: dict):
    req = urllib.request.Request(f"{LOKI}/{path}?" + urllib.parse.urlencode(params))
    req.add_header("Authorization", f"Basic {auth}")
    with urllib.request.urlopen(req, timeout=60) as r:
        return json.loads(r.read())


# Hour-long chunks: one query over the whole window can exceed Grafana's 30s proxy timeout.
CHUNK = 3600 * 10**9
lines = total = 0
t = start
while t < end:
    t2 = min(t + CHUNK, end)
    for query in queries:
        streams = loki("query_range", {"query": query, "start": t, "end": t2, "limit": 100,
                                       "direction": "backward"})
        for stream in streams["data"]["result"]:
            for _, line in stream["values"]:
                lines += 1
                report("loki", f"service={stream['stream'].get('service')}", line)
    span = max(1, (t2 - t) // 10**9)
    count = loki("query", {"query": f'sum(count_over_time({{service=~".+"}}[{span}s]))',
                           "time": t2})
    if count["data"]["result"]:
        total += int(float(count["data"]["result"][0]["value"][1]))
    t = t2
print(f"loki: searched {total} lines in the last {WINDOW}, {lines} prefilter matches")

# 3. Deployer API: the change history the agent will read.
for path in ("/deploys?since=" + WINDOW, "/health"):
    body = get(DEPLOYER + path)
    for item in body.get("changes", [body]) if isinstance(body, dict) else body:
        report("deployer", path, json.dumps(item))
print(f"deployer: {len(get(DEPLOYER + '/deploys?since=' + WINDOW)['changes'])} changes")

# 4. Inspector: the database views the agent reads (sessions with query text, locks, long
# transactions). Not published, so read from inside its container.
import subprocess

FETCH = ("import json,urllib.request\n"
         "for p in ('/db/sessions', '/db/locks', '/db/long-transactions?min_seconds=1'):\n"
         "    print(json.dumps(json.load(urllib.request.urlopen('http://localhost:8000' + p))))\n")
out = subprocess.run(os.environ["COMPOSE"].split() + ["exec", "-T", "inspector", "python", "-c", FETCH],
                     capture_output=True, text=True, timeout=60)
if out.returncode != 0:
    findings.append(f"inspector: could not read its views: {out.stderr.strip()[:200]}")
apps = set()
for line in out.stdout.splitlines():
    body = json.loads(line)
    report("inspector", "views", line)
    apps |= {g["application_name"] for g in body.get("groups", [])}
for app in sorted(apps):
    detail = subprocess.run(
        os.environ["COMPOSE"].split() + ["exec", "-T", "inspector", "python", "-c",
         "import sys,urllib.parse,urllib.request; print(urllib.request.urlopen("
         "'http://localhost:8000/db/sessions/detail?application_name='"
         " + urllib.parse.quote(sys.argv[1])).read().decode())", app],
        capture_output=True, text=True, timeout=60)
    report("inspector", f"sessions/detail {app}", detail.stdout)
print(f"inspector: sessions, locks, long transactions, detail of {len(apps)} applications")

# 5. Files the agent reads, and the text the model sees: tool descriptions and summaries
#    (agent/agent/tools/), prompts (agent/agent/prompts/), recorded tool output (agent/tests/fixtures/).
files = [p for p in Path("catalog").rglob("*") if p.is_file()] + [Path("docs/metrics.md")]
for folder, pattern in (("agent/agent/tools", "*.py"), ("agent/agent/prompts", "*.md"),
                        ("agent/tests/fixtures", "*.json.gz")):
    files += sorted(Path(folder).glob(pattern))
for path in files:
    text = gzip.decompress(path.read_bytes()).decode() if path.suffix == ".gz" else path.read_text()
    for n, line in enumerate(text.splitlines(), 1):
        report("file", f"{path}:{n}", line)
print(f"files: {len(files)} checked (catalog/, docs/metrics.md, agent tools/prompts/fixtures)")

if findings:
    print(f"\nFAIL: {len(findings)} leak(s)")
    for f in findings:
        print("  " + f)
    sys.exit(1)
print("\nPASS: no leaks found")
PY
