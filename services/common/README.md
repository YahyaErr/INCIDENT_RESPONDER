# common

Shared internal package installed by every service: `config` (pydantic-settings), `db` (pool + the
single `connection()` / `transaction()` helper), `http` (httpx client factory), `logging`
(`get_logger`, JSON), `metrics`, `middleware`, `app` (`create_app` with /health, /ready),
`features` (product feature flags, 5s cache) and `control` (internal runtime-control port 9001,
token-protected, no logs or metrics; see docs/decisions/0004-fault-and-feature-flags.md).
