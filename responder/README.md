# responder

The container the responder works in (a person now, the agent's tools in Phase 5). It sits only
on the `responder` network, so it can reach exactly two things: `read-gateway` (reads) and the
`executor` (approved changes). No Docker socket, no volumes, no secrets, read-only filesystem,
non-root, every capability dropped.

`make responder-shell` opens a shell. Commands (`responder/tools.py`, one file, stdlib only):

| Command | What |
|---|---|
| `q '<promql>' [window]` | Prometheus instant query, or a range over the last window (`15m`, `2h`) |
| `logs '<logql>' [window]` | Loki lines (default 15m, newest 200), JSON lines shown as level, message, error, route, status, trace |
| `changes [window]` | deploys, config changes, scaling, feature flags (default 2h) |
| `alerts` | firing and pending alerts with their start time (Prometheus `ALERTS`) |
| `db sessions` / `db detail <app>` / `db locks` / `db long-tx [seconds]` | Postgres sessions, blocked sessions, long transactions |
| `act <action> '<json>' --incident <id> --dry-run` | executor dry run; prints the `make approve` command for a human |
| `act <action> '<json>' --incident <id> --token <token>` | the real call with a token from `make approve` |

Environment: `READ_GATEWAY_URL`, `EXECUTOR_URL`, `RESPONDER_ID` only.
`make check-responder-isolation` proves what it can and cannot reach.
