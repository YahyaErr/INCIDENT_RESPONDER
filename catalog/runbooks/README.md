# runbooks

> DRAFT - to be verified in drills

One runbook per failure category. Each has: Signs, Investigate (PromQL/LogQL with our metric
names, see docs/metrics.md), Mitigate, Escalate when. Alerts link to the most likely category in
`runbook_url`; the same symptom can have several causes, so check the others listed here.

| Symptom (alerts) | Start with | Also consider |
|---|---|---|
| MemoryGrowth | memory-leak | bad-deploy |
| HighErrorRate | bad-deploy | bad-config, feature-regression, risky-rollback, db-connection-exhaustion, dependency-down |
| HighLatencyP95 | bad-deploy | lock-contention, external-dependency, db-connection-exhaustion |
| ServiceDown, ServiceRestarted | bad-deploy | memory-leak, capacity-config, queue-stalled |
| DBPoolSaturated, PostgresConnectionsHigh | db-connection-exhaustion | capacity-config, lock-contention |
| IdleInTransaction | lock-contention | |
| RedisDown | dependency-down | |
| QueueBacklog, NotifierStalled | queue-stalled | dependency-down |
| ProviderErrors | external-dependency | bad-config |
| DiskAlmostFull | capacity-config | |

First step for any alert: `make deploys since=2h` (deploys, config changes, scaling, feature
flags) and line the changes up with when the symptom started.

Owners and escalation contacts: ../escalation.yaml.
