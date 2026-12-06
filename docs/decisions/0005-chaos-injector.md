# 0005: Chaos injector, scenarios and verification (Phase 3, Part C)

## Context
Scenarios must be injectable on demand, reproducible, diagnosable from Prometheus and Loki
alone, and their ground truth must never be readable by the agent. Everything the agent sees
must look like a real incident (CLAUDE.md, no-leak rule).

## Decisions

### A separate compose project
The injector (`chaos/`, FastAPI) and its Docker socket proxy run as compose project
`incident-lab-chaos` (`docker-compose.chaos.yml`), not as services of `incident-responder`:
- Alloy ships logs and cAdvisor exports metrics only for containers labelled
  `com.docker.compose.project=incident-responder`, so the injector is invisible in Loki and
  Prometheus without any special-case rule.
- Ground truth and run records: SQLite on volume `incident-lab-chaos_chaos_data`. Each run stores
  a frozen copy of its scenario (ground truth included), so later edits of a file do not change
  what a past run was graded against.
- It joins the main project's internal `backend` network (external network) because it must reach
  the control ports, the deployer, Postgres, Redis and Prometheus. The API also requires
  `X-Chaos-Token`, so a client that can reach the network but has no token (Phase 5: the agent
  must not be on `backend` anyway) cannot read anything.
- Published on 127.0.0.1:8090 only. The Makefile passes `MAIN_PROJECT` because `-p` replaces
  `COMPOSE_PROJECT_NAME` during interpolation.
- `make up` starts it after the main stack; `make reset` stops it and keeps its volume (run
  history survives a full reset).

### Its own Docker socket proxy
wollomatic/socket-proxy 1.14.0, same hardening as the deployer's proxy (uid 0, all capabilities
dropped, read-only, no-new-privileges, internal network shared only with the injector,
`-allowfrom=chaos`):

| Method | Allowed | Why |
|---|---|---|
| GET | `/_ping`, `/containers/json`, `/containers/{id}/json` | find containers, read state, image and env |
| POST | `/containers/{id}/start\|stop\|restart\|kill\|pause\|unpause` | docker steps, soft reset |

No create, remove, exec, archive or image calls: deploys, config changes and scaling always go
through the deployer, so they land in the change history exactly as a pipeline's would (actor
`ci-pipeline`, neutral messages from the deployer: `payments: release 1.0.1`,
`payments: update PROVIDER_URL`, `orders: scale to 4`). Checked: create, exec and image list
return 403, DELETE 405.

### Held SQL sessions in the injector process
`sql_session` opens an asyncpg connection as `app_rw` with the scenario's `application_name`
(`reporting-job`), runs the statements in a transaction and leaves it idle in transaction.
Postgres shows exactly what a separate reporting job would (pid, application_name, state, locks);
a container would add a Docker create permission for no extra signal. Reset closes it and
terminates any leftover backend with that application_name.

### Fault flags that survive restarts
`reapply: true` starts a loop (every 5s) that sets the flag again when the process lost it. A
latent defect is in the code, so a restart must only buy time (S02, S07).

### Soft reset compares with the baseline
Every step compares the current state with the baseline and acts on differences only, so the
reset is idempotent and also undoes changes a person made during a drill (e.g. a config
change), not only the injector's own. Baseline sources: tags from `.env`, provider settings from
`.env`, env captured from containers compose created (config-hash is not `deployer`), 1 replica,
every feature flag off, no fault flags. Release migrations newer than the baseline tag are
reverted from a small table (`MIGRATION_REVERTS`). It ends when every container is healthy and
no non-info alert is pending or firing; ServiceRestarted (info) is excluded because the reset
itself restarts services.

### Other no-leak measures
- Alloy drops the k6 container's logs (load-generator output names its "scenarios").
- `scripts/check-no-leaks.sh` (`make check-no-leaks`) searches Loki (all lines in a window,
  default 24h), every Prometheus metric name and label value, the deployer's `/deploys`, and
  catalog/ plus docs/metrics.md for: chaos, fault, inject, scenario, scenario ids, fault flag
  names and their parameters, the control port and its paths. Kernel page-fault metric names
  (`pgfault`, `pgmajfault`) are allowlisted.

### Verification
`scripts/verify-scenario.py` (stdlib only): soft reset, k6 at 20 rps until refund traffic has
started plus 60s, inject, poll `/api/v1/alerts` every 10s until each expected alert fired (or its
limit passed), stop k6, soft reset. Alert times are measured from the run's `incident_start`.

## New dependency
PyYAML 6.0.4 (chaos package only): the scenario files are YAML and Python has no YAML parser.
