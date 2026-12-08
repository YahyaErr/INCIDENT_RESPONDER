# chaos

Chaos injector: injects failure scenarios on demand and restores the baseline. Scenario ground
truth and run records live only here (SQLite on the `chaos_data` volume); the agent can never
read them. Design: docs/decisions/0005-chaos-injector.md.

- Separate compose project `incident-lab-chaos` (`docker-compose.chaos.yml`), started by
  `make up`. Alloy and cAdvisor only collect the main project, so the injector never appears in
  Loki or Prometheus.
- API on 127.0.0.1:8090, header `X-Chaos-Token` (= `CHAOS_TOKEN` in secrets/host.env):
  `GET /scenarios`, `GET /scenarios/{id}`, `POST /scenarios/{id}/inject` -> `run_id`,
  `GET /runs/{run_id}`, `POST /reset`.
- Make: `make scenarios`, `make inject id=S03`, `make soft-reset`, `make verify-scenario id=S03`,
  `make verify-all`, `make check-no-leaks`.

## Scenario files: `scenarios/<id>-<slug>.yaml`
Schema in `chaos/schema.py` (pydantic, extra keys rejected); `make lint` runs
`python -m chaos.validate` (schema, unique ids, file names, alert names exist in alerts.yml,
fault flag names exist).

| Field | Meaning |
|---|---|
| `id`, `title`, `category`, `difficulty` | `S01`..; category = a runbook in catalog/runbooks/; difficulty 1-3 |
| `inject` | steps, run in order (see below); `mark_start: true` on one step starts the incident clock there (default: first step) |
| `expected_alerts` | `{name, service?, within_minutes}`: must fire within that time of the incident start |
| `ground_truth` | `{service, category, mechanism, trigger}` |
| `expected_outcome` | `resolve`, `mitigate_and_escalate` or `escalate_only` |
| `valid_fixes`, `traps` | what fixes it; plausible actions that do not (or make it worse) |
| `resolved_when` | `{promql, for_minutes}`: resolved when the query returns a sample at every 15s step of the last `for_minutes` |
| `notes` | free text |

Steps (`action:`):

| Action | Fields | Done through |
|---|---|---|
| `set_fault_flag` | service, flag, params, reapply | control port 9001; `reapply` sets it again after every restart |
| `deploy` | service, tag | deployer (actor `ci-pipeline`, message `<svc>: release <tag>`) |
| `config` | service, key, value | deployer `/config` (value null removes the key) |
| `scale` | service, replicas | deployer `/scale` |
| `feature_flag` | flag, enabled | SQL with `app.actor = 'ci-pipeline'` (audited) |
| `provider_config` | latency_ms, error_rate | mock-provider control port `/admin/config` |
| `docker` | service, op (stop, pause, kill) | the injector's socket proxy |
| `sql_session` | application_name, sql | opens a session as `app_rw`, runs the statements in a transaction and leaves it idle in transaction (holding its locks) |
| `wait` | seconds | |
| `ramp` | target (provider_config or set_fault_flag), service, flag, param, values, every_seconds | raises a parameter step by step |

## Soft reset (`POST /reset`)
Idempotent; each step acts only on a difference from the baseline:
1. mark open runs reset, cancel running steps and re-apply loops, close held SQL sessions and
   terminate leftover ones (by application_name)
2. start stopped / unpause paused containers of the main project
3. mock-provider latency and error rate back to `.env` values
4. scale every service back to 1 replica
5. clear fault flags (the service is restarted afterwards to drop leaked memory/connections)
6. remove malformed jobs from `notifications` and `notifications:processing`
7. every feature flag off (actor `ci-pipeline`)
8. revert release migrations of releases newer than the baseline tag (orders 1.1.0 rename)
9. redeploy the baseline tags from `.env`
10. config: env of each service compared with the baseline env (captured from containers
    compose created) and every difference reverted through the deployer
11. restart crash-looping containers, then wait until every container is healthy and no
    alert other than severity=info is pending or firing (timeout 10 min, HTTP 503 if not)

`make reset` stays the full reset (wipes volumes).
