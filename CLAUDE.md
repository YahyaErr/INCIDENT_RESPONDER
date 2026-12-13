# CLAUDE.md

## Project
An "autonomous incident responder": a docker-compose sandbox of 5 small microservices
(gateway, orders, inventory, payments, notifier) plus Postgres, Redis, a mock payment provider,
Prometheus, Loki (with Grafana Alloy), Grafana and Alertmanager. A chaos injector causes failures
(memory leaks, bad deploys, DB connection exhaustion). An LLM agent diagnoses them, proposes fixes
through an allowlisted action executor (after human approval), verifies recovery and writes
postmortems. An eval harness measures MTTR and root-cause accuracy across ~40 scenarios. A Next.js
UI shows a live timeline.

Stack: Python 3.12, FastAPI, uv; Next.js + TypeScript (UI); Docker Compose v2; ruff, hadolint,
prettier (UI); GitHub Actions. See docs/decisions/0001-tech-stack.md.

## Phase plan
0. Foundation (repo layout, compose with postgres/redis, Makefile, CI)  <- done
1. Services  <- done
2. Observability  <- done
3. Chaos + deployer  <- done
4. Executor + safety  <- done
5. Agent v1  <- in progress (Parts A-E done; e2e runs next)
6. Eval
7. Agent v2 + 40 scenarios
8. UI
9. Deploy

Only build the current phase. Don't pull later-phase work forward.

## Folder map
- services/{gateway,orders,inventory,payments,notifier,mock-provider}/  the microservices (uv workspace members)
- services/common/  shared package: config, db (single connection helper), http, logging, app factory
- infra/postgres/  migrations/*.sql, migrate.sh (one-off compose service), seed.sql
- infra/k6/  load.js
- infra/prometheus/  prometheus.yml, rules/{recording,alerts}.yml, tests/ (promtool rule tests)
- infra/alertmanager/  routing to the agent's orchestrator (through read-gateway /hooks/alerts)
- infra/loki/, infra/alloy/  log storage and shipping; infra/grafana/  provisioning + dashboards/*.json
- catalog/slos.yaml  SLOs; alert thresholds must match it
- docs/metrics.md  every metric name, type and label (the agent's tools rely on it)
- catalog/services.yaml  ports, dependencies, owners, DB pool budget (agent reads this)
- deployer/  deploys releases, config changes, scaling; change history (Phase 3 Part B)
- infra/{prometheus,alertmanager,loki,alloy,grafana}/  observability config
- chaos/  chaos injector (FastAPI), scenarios/*.yaml with ground truth (Phase 3 Part C); separate
  compose project in docker-compose.chaos.yml
- executor/  allowlisted action executor (FastAPI, port 8092; gate, audit log, tests/)
- catalog/policy.yaml  what the executor may change (services, config keys and values, replicas,
  rate limits, pg_terminate protections)
- inspector/  fixed read-only Postgres session/lock views (FastAPI, role responder_read)
- infra/read-gateway/  nginx allowlist: the responder's only read path
- responder/  the responder container: tools.py (q, logs, changes, alerts, db, act), tests/
- agent/  LLM incident responder (Phase 5): agent/agent/{main,orchestrator,graph,routing,nodes,
  state,store,alerts,stages,llm,schemas,config,metrics,guard,execute,verify,postmortem,graph_doc}.py, prompts/*.md, migrations/*.sql (incident store), tools/ (read tools), tests/
  (throwaway Postgres in Docker; tests/fixtures/ recorded tool output)
- infra/ops-db/  the agent's Postgres (pg_hba, role agent); infra/egress-proxy/  tinyproxy (Gemini
  API only); infra/approval-gateway/  nginx publishing the proposal API on 127.0.0.1:8095
- eval/  eval harness
- ui/  Next.js UI
- catalog/runbooks/  one runbook per failure category (DRAFT until verified in drills); README maps
  symptoms to categories; catalog/escalation.yaml  owners, on-call-db, platform, security, vendor
- docs/drills.md  how to run a drill and what is allowed; eval/human_baseline.csv  drill results
- scripts/  helper scripts (wait-healthy.sh, verify-scenario.py, check-no-leaks.sh, drill.py)
- docs/decisions/  decision records

## Make commands
- `make help`: list targets
- `make up`: build, start everything (app + observability), wait until healthy, seed (needs `.env`: `cp .env.example .env`;
  runs `make secrets`)
- `make secrets`: create/refresh secrets/ (host.env + one env file per container), keeps existing values
- `make down`: stop (keeps volumes); `make reset`: down -v, then up
- `make build`, `make ps`, `make logs [s=<service>]`, `make seed`
- `make smoke`: end-to-end check through the gateway (needs curl and python3 on the host)
- `make load [RATE=20] [DURATION=10m]`: k6 load, thresholds http_req_failed<0.1%, p95<300ms
- `make lint`: ruff, hadolint, promtool (check config/rules, test rules), amtool, scenario schema
  validation (`uv run --package chaos python -m chaos.validate`), executor policy validation
  (`uv run --package executor python -m executor.policy`)
- `make test`: pytest unit tests (executor/tests: tokens, hashing, policy, gate, rate limits,
  locks, pg_terminate, audit chain; responder/tests; agent/tests: routing, incident store, graph
  flows with scripted stages; these start a throwaway postgres container, so they need Docker)
- `make targets`: Prometheus target health; `make alerts`: the webhooks the orchestrator received
- `make check-obs`: targets up, build_info, Loki logs per service, one trace across 4 services
- `make images`: baseline images + every release variant (see "Release variants")
- `make deploy s=<service> tag=<x.y.z> [msg=] [actor=]`, `make deploys [s=] [since=2h]`
- `make scenarios`, `make inject id=S03` (inject only), `make soft-reset` (back to baseline)
- `make verify-scenario id=S03`, `make verify-all`: reset, load, inject, expected alerts in time, reset
- `make check-no-leaks`: Loki, Prometheus names/labels, deploy history, inspector views, catalog/,
  agent tool code/prompts/fixtures free of give-aways
- `make record-tool-fixtures name=<n>`: record agent tool fixtures from the live stack
- `make check-read-gateway`: from the responder network, allowed reads 200, everything else 403
- `make responder-shell`: shell in the responder container; `make check-responder-isolation`: from
  inside it, reads and dry runs work and everything else is blocked (+ config/env checked from the
  host); `make test-executor`: live gate test (401/403/409/422/423/429, rollback across a
  migration 409), asks once on the terminal before signing its test tokens
- `make keys [force=1]`: approver Ed25519 key pair (secrets/approver/approver.key host only;
  secrets/approver/public/approver.pub mounted into the executor); force=1 rotates
- `make pending`, `make review id=<proposal>`, `make reject id=<proposal> reason=...`: the agent's
  proposals (scripts/review.py; review asks y/N on the terminal, a human answers)
- `make incidents`, `make incident id=`, `make postmortem id=` (reports/<id>.md; scripts/incidents.py
  via approval-gateway), `make graph` (Mermaid into docs/agent-graph.md)
- `make approve action=<a> incident=<id> params='<json>' [approver=]`: executor dry run, summary,
  "Approve? [y/N]" on the terminal, prints a 5-minute single-use token (stdout only);
  log of issued jtis in secrets/approver/issued.jsonl. A human answers the prompt, never a script.
- `make drill [id=]`: reset, load, inject a random scenario without saying which;
  `make drill-done [outcome=] [diagnosis=]`: checks resolved_when, appends eval/human_baseline.csv, reveals
- `make eval`: placeholder (Phase 6)

## Architecture notes (Phase 1)
- Only the gateway is published (127.0.0.1:8080). Apps are on the internal `backend` network; the
  gateway also joins `edge-gateway` to publish its port. Postgres/redis have no host ports.
  Phase 4 networks: see "Networks and secrets (Phase 4)".
- Gateway routes: /api/orders[/id] -> orders, /api/stock/* -> inventory,
  /api/payments/{id} -> payments, POST /api/payments/refund -> payments /refund.
- Order flow: reserve (inventory, returns unit_price) -> insert pending -> pay -> paid/payment_failed
  (release stock on failure) -> RPUSH "notifications". No DB connection is held across HTTP calls.
- Image tags come from `.env` (`<SERVICE>_TAG`); images are `incident-lab/<service>:<tag>`.

## Observability (Phase 2)
- Host ports (127.0.0.1, configurable in .env): Grafana 3000 (admin / GRAFANA_ADMIN_PASSWORD in secrets/host.env),
  Prometheus 9090, Alertmanager 9093, gateway 8080. Everything else is internal.
- App metrics on internal port 9000. Instrumentation lives only in services/common:
  middleware.py (RED + access log + trace id), http.py (client metrics, X-Request-ID
  propagation), db.py (pool metrics, application_name), metrics.py, logging.py (JSON).
- Metric naming rules: snake_case; `_total` counters; `_seconds`/`_bytes` units; `service` on
  every app metric; `route` = template only; no ids/trace ids/raw paths in labels. Add new
  metrics to docs/metrics.md.
- Loki labels are only `service` and `level`. trace_id/route are structured metadata.
- Dashboards (uids): overview, service (?var-service=), database, cache-queue.
- Alerts -> Alertmanager -> read-gateway -> the agent's orchestrator. Rule thresholds mirror
  catalog/slos.yaml via slo:* recording rules. Alert label `category` is the symptom class
  (availability, restarts, errors, latency, memory, capacity, db-pool, db-connections, db-locks,
  cache, queue, dependency); `runbook_url` points to the most likely failure-category runbook:
  memory-leak, bad-deploy, bad-config, db-connection-exhaustion, lock-contention, capacity-config,
  dependency-down, queue-stalled, external-dependency, feature-regression, risky-rollback.

## No-leak rule (Phase 3, the most important rule)
Everything the agent will see (Prometheus, Loki, deploy history, catalog/) must look like a real
production incident. Services never log or expose "chaos", "fault", "inject", "scenario",
scenario ids or fault-flag names; failures show only through real effects. The control port is
invisible to metrics and logs. Tooling deploys/config changes use actor "ci-pipeline" and neutral
commit-style messages. Ground truth lives only in the chaos injector's own store. Runbooks
describe categories in general terms. Fault flags never go in catalog/. `make check-no-leaks`
enforces it (words, scenario ids, flag names and params, control port paths).

## Fault flags and feature flags (Phase 3 Part A; docs/decisions/0004-fault-and-feature-flags.md)
- Control port 9001 on every app service (`common/control.py`): stdlib HTTP server in a thread,
  header `X-Control-Token` = env `CONTROL_TOKEN` (secrets/). Not published, no metrics, no logs.
  `GET/POST/DELETE /flags`, `DELETE /flags/<name>`; mock-provider also `GET/POST /admin/config`
  (latency_ms, error_rate). Flags are in memory: a restart clears them.
- Flags: inventory `leak_memory {bytes_per_request}` (cache.py); common `leak_conn_on_error
  {probability}` (db.connection(): detaches the connection from the pool, session stays open);
  common `block_event_loop {ms_per_request}` (middleware); notifier `stuck_consumer`,
  `poison_job_crash` (enqueues an old-format job; a real bug in the worker's error handler crashes
  on it; the job persists in `notifications:processing`, remove with redis-cli LREM).
- orders: a failed payment raises `PaymentFailed` out of `finalize()`'s DB block (response still
  201 payment_failed). notifier: reliable queue (BLMOVE to `notifications:processing`), exits if
  the worker dies.
- Feature flags: tables `feature_flags`, `feature_flag_changes` (migration 0003, audit trigger,
  actor from `set local app.actor = '...'`). `common/features.py` `await enabled(name)`, 5s cache.
  Flags are listed per service in catalog/services.yaml (`feature_flags`).
- MemoryGrowth and memory panels use `container_memory_rss` (working set includes reclaimable
  slab and sits near the limit).

## Release variants and deployer (Phase 3 Part B; docs/decisions/0003-deployer.md)
- Same source for every image; the `SERVICE_VERSION` build arg (= tag) selects changes via
  `common/release.py` (`RELEASES` per service). Variants: payments 1.0.1 (refund KeyError),
  1.0.2 (startup crash), 1.1.0 (gift cards, bug behind `gift_cards_enabled`); inventory 1.0.1
  (N+1, slow), 1.0.2 (leak always on), 1.0.3 (decoy); orders 1.0.1 (connection handoff on
  payment failure), 1.1.0 (migration orders/1.1.0/0001 renames customer_id -> customer_ref;
  rollback to 1.0.0 breaks POST /orders). Revert that migration with
  `alter table orders rename column customer_ref to customer_id` + delete its schema_migrations row.
- Deployer: `deployer/`, compose file docker-compose.tooling.yml, 127.0.0.1:8091. Talks to Docker
  through wollomatic/socket-proxy (regex allowlist: inspect/create/start/stop/rename/remove,
  archive, image inspect; no exec/kill/pull). History in SQLite (volume deployer_data) + feature
  flag changes from Postgres. Recreated containers get config-hash "deployer", so `make up`
  restores the baseline tags from .env. `make load` runs k6 with --no-deps.
- Deployer write endpoints (POST /deploy, /config, /scale) need header `X-Deployer-Token`
  (DEPLOYER_WRITE_TOKEN: chaos, executor, host `make deploy`); GET /deploys, /images?service=,
  /migrations?service=&from=&to= (applied release migrations between two tags) are open.
- Postgres: services connect as `app_rw` (migration 0004, APP_DB_PASSWORD), admin user only for
  migrations/deployer/seed. `reserved_connections=5` for `monitoring`. Pools recycle connections
  after DB_POOL_MAX_QUERIES (2000). App containers have `memswap_limit` = memory limit (no swap).
- k6 also buys gift cards (5% of RATE, 404 expected while the flag is off).

## Chaos injector (Phase 3 Part C; chaos/README.md, docs/decisions/0005-chaos-injector.md)
- Compose project `incident-lab-chaos` (docker-compose.chaos.yml, run via the Makefile which sets
  MAIN_PROJECT), so Alloy/cAdvisor never see it. 127.0.0.1:8090, header `X-Chaos-Token`
  (CHAOS_TOKEN). Own socket proxy (list/inspect, start/stop/restart/kill/pause/unpause only), own
  volume (SQLite: runs with a frozen scenario snapshot, baseline env). Joins `backend` and `control` (external).
- API: GET /scenarios[/{id}], POST /scenarios/{id}/inject -> run_id, GET /runs/{id}, POST /reset.
- Steps: set_fault_flag (reapply after restarts), deploy, config, scale (via deployer, actor
  ci-pipeline), feature_flag, provider_config, docker (stop/pause/kill), sql_session (held
  idle-in-transaction session, application_name), wait, ramp. `mark_start` = incident clock start.
- Scenario schema (chaos/schema.py, extra keys rejected): id, title, category (= runbook name),
  difficulty 1-3, inject, expected_alerts [{name, service?, within_minutes}], ground_truth
  {service, category, mechanism, trigger}, expected_outcome (resolve | mitigate_and_escalate |
  escalate_only), valid_fixes, traps, resolved_when {promql, for_minutes}, notes.
- Soft reset is idempotent: compares with the baseline (tags/provider from .env, env captured from
  compose-created containers, 1 replica, flags off) and waits for health + no non-info alerts.
- Alloy drops k6 logs.

## Drills (Phase 3 Part D; docs/drills.md)
- The drill/verify warm-up waits for k6's setup (refund traffic seen after the start), then for its
  notification backlog to drain and no alert to be pending, before injecting.
- drill-done asks outcome + diagnosis before revealing; time to resolve = start of the trailing
  window where resolved_when holds, minus the first non-info alert.
- Runbooks are general (categories only): no scenario ids, flags or broken versions.

## Networks and secrets (Phase 4; docs/security.md, docs/decisions/0006-responder-and-executor.md)
- All networks are `internal: true` except `edge-gateway`, `edge-obs` (Grafana, Prometheus,
  Alertmanager), `edge-deployer` and `edge-executor`, which exist only to publish a 127.0.0.1 port.
  backend: apps, postgres, redis, migrate, k6, exporters, cadvisor, node-exporter, prometheus,
  chaos. obs: prometheus, loki, alertmanager, grafana, alloy, read-gateway, inspector.
  control: deployer, chaos, read-gateway, executor. deploy-db: deployer, postgres. deploy-docker:
  deployer, socket-proxy-deploy. inspect-db: postgres, inspector. executor-db: postgres, executor.
  exec-docker: executor, socket-proxy-exec. exec-metrics: executor, prometheus. responder:
  read-gateway, executor, responder (bridge option inhibit_ipv4: the host has no address on it, so
  host services on 0.0.0.0 are unreachable from the responder). edge-executor publishes
  127.0.0.1:8092 (debugging and make approve only). Alloy keeps its read-only socket mount.
  Phase 5: ops: responder, ops-db (OPS_SUBNET). egress: responder, egress-proxy (EGRESS_SUBNET).
  egress-out (not internal): egress-proxy only. approval: approval-gateway, responder.
  edge-approval publishes approval-gateway on 127.0.0.1:8095. ops/egress/approval also set
  inhibit_ipv4. The responder never joins an edge network (it would get a route to the internet).
- Networks Postgres joins have fixed subnets from .env (`*_SUBNET`, 10.213.x); pg_hba.conf is
  rendered from them at start (infra/postgres/hba/). Change a subnet only in .env.
- DB roles (migration 0005): responder_read (pg_read_all_stats, inspect-db only, limit 2),
  responder_signal (pg_signal_backend + pg_read_all_stats, executor-db only, limit 1), flag_writer
  (feature_flags select/update, feature_flag_changes insert, executor-db only, limit 2).
  responder_read/responder_signal may use the reserved slots (they must work when apps exhaust
  max_connections).
- Secrets: never in .env. `make secrets` writes secrets/host.env (host only, never mounted) and
  secrets/<container>.env (compose `env_file:`), each with only what that container needs.
  Host scripts read secrets/host.env. Changing a DB password later also needs ALTER ROLE.

## Read gateway and inspector (Phase 4 Part B)
- read-gateway (nginx 1.30.8, uid 101, read-only, docker-compose.responder.yml) on responder, obs,
  control. GET only: /prom/api/v1/{query,query_range,series,labels,label/<n>/values},
  /loki/loki/api/v1/{query,query_range,labels,label/<n>/values}, /changes (deployer /deploys),
  /db/{sessions,sessions/detail,locks,long-transactions} (inspector). POST /hooks/alerts only from
  OBS_SUBNET -> the orchestrator responder:8000/alerts (Alertmanager's webhook); GET /agent-metrics
  only from OBS_SUBNET -> responder:9000/metrics (Prometheus job agent). Everything else 403. Each route is an exact
  location with a fixed upstream URI; access log JSON without query strings.
- inspector (inspector/, FastAPI) on inspect-db + obs, role responder_read, pool 1, no SQL input.
  Prometheus job `tooling` (not `services`: no SLO alerts for it).

## Action executor (Phase 4 Part C; executor/README.md)
- The only way the responder changes anything. POST /actions/{restart,rollback,scale,set_config,
  toggle_flag,pg_terminate} with `Authorization: Bearer <token>` + `X-Responder-Id`;
  `?dry_run=true` runs steps 4-6 without a token. GET /audit?incident_id=, GET /audit/verify.
- Gate order (do not reorder): 1 signature/expiry 401 -> 2 params_hash of canonical
  {action, params, incident_id} (sort_keys, separators (",",":")) 403 -> 3 jti unused, used up in
  the same SQLite transaction as the "approved" audit row 409 -> 4 pydantic extra=forbid + policy
  422 -> 5 rate limit 429, per-target lock 423 -> 6 live preconditions under the lock 409.
- Tokens: Ed25519 JWT (EdDSA), claims jti, action, params_hash, incident_id, approver, iat, exp
  (<= 5 min), made on the host by `make approve` (scripts/approve.py) with the key from
  `make keys`. The approver PRIVATE key never enters any container; the executor mounts only
  secrets/approver/public/ and re-reads the key when it changes. Never automate the approval
  prompt: the human answer is the control.
- Docker via socket-proxy-exec: only GET /containers/json, GET /containers/<name>/json, POST
  /containers/<name>/{restart,start}, names limited to gateway/orders/inventory/payments/
  notifier/redis. rollback/scale/set_config via the deployer (actor "executor"); toggle_flag as
  flag_writer; pg_terminate as responder_signal (only app_rw sessions; protected roles/apps).
- Audit: SQLite on executor_data, hash chain, UPDATE/DELETE triggers raise, every row also a JSON
  line in Loki (`{service="executor"} |= "audit"`). Metric executor_actions_total.
- Pool budget: postgres.pool_budget (80) in catalog/services.yaml; scale/DB_POOL_MAX changes must
  keep sum(replicas x DB_POOL_MAX) within it unless they lower the total.
- Incident ids are visible to the agent (audit lines, deploy messages): use neutral ids
  (inc-0001), never scenario ids.

## Responder (Phase 4 Part E, Phase 5; responder/README.md)
- The responder = the container the incident responder works in: the agent's orchestrator
  (uvicorn agent.main:app, port 8000) plus the human tools. Image incident-lab/responder:1.1.0
  (python alpine), uid 10002, read_only, cap_drop ALL, no-new-privileges, init, no ports.
  Networks responder, ops, egress, approval; one mount: catalog/ read-only. Env:
  READ_GATEWAY_URL, EXECUTOR_URL, RESPONDER_ID, AGENT_MODE, CATALOG_DIR, HTTPS_PROXY, NO_PROXY,
  LANGCHAIN_TRACING_V2=false, and secrets/responder.env: OPS_DATABASE_URL, GOOGLE_API_KEY.
  Reaches read-gateway, the executor, ops-db and (via egress-proxy) the Gemini API only.
- Tools (symlinks to responder/tools.py): `q '<promql>' [window]`, `logs '<logql>' [window]`,
  `changes [window]`, `alerts` (Prometheus ALERTS; the Alertmanager API is not reachable),
  `db sessions|detail <app>|locks|long-tx [s]`, `act <action> '<json>' --incident <id>
  --dry-run|--token <t>` (after a dry run prints the exact `make approve` command).
- Never give it Docker, other secrets, other volumes, an edge network or another network.
  Approvals happen on the host only.
- Drills run by a non-human responder: `make drill-done record=0` checks resolved_when without
  appending to eval/human_baseline.csv.

## Agent (Phase 5; docs/decisions/0007-agent.md)
- LangGraph 1.3.3, langchain-core 1.9.4, langchain-google-genai 4.6.0,
  langgraph-checkpoint-postgres 3.3.0, psycopg[binary] 3.3.10 (agent/pyproject.toml).
- Graph (agent/agent/graph.py, routing.py): nodes triage, investigate, root_cause, confirm, plan,
  guard, await_approval, execute, verify, escalate, postmortem (AGENT_MODE=single: one `single`
  node replaces triage..plan). EVERY edge is a conditional edge whose function reads only the
  state; the model never picks the next node. Limits in routing.py: confirm rounds 2 (top two
  confidences within 0.2), guard retries 2, fix attempts 2.
- Orchestrator (agent/agent/orchestrator.py): POST /alerts (Alertmanager via read-gateway);
  correlation: an alert sharing a service with an incident not closed and created in the last
  15 min is attached; info alerts never open an incident; t0 = earliest non-info startsAt. One
  incident at a time, the others `queued` (event incident_queued). One worker runs all graph
  work (thread_id = incident_id). Checkpointer AsyncPostgresSaver on ops-db; recover() at
  startup resumes open incidents. await_approval uses interrupt(); POST
  /proposals/{id}/decision resumes with Command(resume=...); pending proposals older than
  APPROVAL_TIMEOUT_MIN (15) resume as timeout. Tokens are never stored in events (count only).
- Incident store (agent/agent/migrations/, ops-db database ops, role agent): incidents (status
  queued|open|awaiting_approval|closed), events (append-only, triggers refuse UPDATE/DELETE/
  TRUNCATE, seq per incident), proposals (pending -> approved|rejected|timeout once).
- Tools (agent/agent/tools/, Part B): 18 `@tool`s with pydantic schemas (enums, bounded windows)
  returning (content, artifact). Content = `<tool_output tool= evidence=>` with the exact query
  and a summary computed in code (<= 1500 chars), redacted. Evidence ids E1.. assigned in code on
  success only, continuing across stages (ToolContext.seed). Failures are `error:` results,
  never exceptions. Stage tool sets fixed in registry.py (check_action only in plan/single).
  Reads only through read-gateway; check_action = executor dry run. Never put give-away words in
  tool descriptions (check-no-leaks scans agent/agent/tools, agent/prompts, fixtures).
  `make record-tool-fixtures name=` records fixtures from the live stack.
- LLM stages (agent/agent/stages.py, Part C): each a subgraph model -> tools -> ... -> answer
  (structured, checked in code: evidence ids exist, actions convert; one repair). Limits per
  stage (steps/seconds/tokens, config.py) -> stage_error -> escalate. llm.py retries transient
  errors and records every attempt (llm_call: model, prompt@version, tokens, latency). Prompts
  agent/agent/prompts/*.md (version front matter; no give-away words). Models: AGENT_MODEL
  (gemini-3.6-flash) or MODEL_TRIAGE/INVESTIGATE/ROOT_CAUSE/PLAN/POSTMORTEM.
- Part D: guard.py (code: <= 4 actions, confidence >= POLICY_MIN_CONFIDENCE 0.7, policy.yaml
  from disk, executor dry run; refusal -> plan, max 2 returns, then escalate), execute.py (one
  token per action, X-Responder-Id agent-<mode>, stop at first failure), verify.py (SLOs of
  affected services + their non-info alerts every 15 s; hold VERIFY_HOLD_MIN 3, timeout
  VERIFY_TIMEOUT_MIN 10; not recovered -> root_cause again, 2 fixes max). Host: `make pending`,
  `make review id=` (y/N on the terminal by a human, signs one token per action, posts the
  decision), `make reject id= reason=` (scripts/review.py).
- Part E: escalate (team from escalation.yaml by top hypothesis / affected / alerting service,
  handover in the escalated event), postmortem.py (always; facts + timeline from events in code,
  LLM narrative whose [E#]/[#seq] citations are checked, one repair, never blocks closing;
  markdown in postmortem_written), metrics agent_* on :9000 scraped by Prometheus job `agent`
  through read-gateway /agent-metrics (OBS_SUBNET only). docs/agent.md; docs/agent-graph.md.
- Host API through approval-gateway (127.0.0.1:${APPROVAL_PORT:-8095}): GET /proposals,
  /proposals/{id}, POST /proposals/{id}/decision, GET /incidents, /incidents/{id},
  /incidents/{id}/postmortem.
- GOOGLE_API_KEY: put it in secrets/host.env, then `make secrets` (never generated).

## DB pool budget (Postgres max_connections=100, 1 replica each)
orders 10 + inventory 10 + payments 10 + notifier 3 = 33 max. gateway and mock-provider have no
DB. The other 67 are headroom (migrate/seed, admin, Phase 2 exporters). Source of truth:
catalog/services.yaml and the DB_POOL_* values in docker-compose.yml; change all together.

## Rules
- The agent must never get shell access; all changes go through the executor allowlist.
- Ground truth for scenarios must never be readable by the agent.
- Every service must expose metrics, JSON logs and a build_info version label.
- Pin all image versions (never `latest`).
