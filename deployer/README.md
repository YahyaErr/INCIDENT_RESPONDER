# deployer

Rolls out service releases, config changes and scaling through a restricted Docker socket proxy,
and keeps the change history (SQLite on its own volume, merged with feature flag changes).
Published on 127.0.0.1:8091. See docs/decisions/0003-deployer.md.

- `POST /deploy {service, tag, actor, message}`
- `POST /config {service, key, value, actor, message}` (`value: null` removes the key)
- `POST /scale {service, replicas, actor, message}`
- `GET /deploys?service=&since=` (`since`: ISO-8601 or `30m`, `2h`, `1d`)
- `GET /images?service=`: release tags available locally
- `GET /migrations?service=&from=&to=`: release migrations recorded in `schema_migrations` for
  releases in (lower, upper] of the two tags (non-empty = a rollback would cross a migration)

POST endpoints require header `X-Deployer-Token` (`DEPLOYER_WRITE_TOKEN`, held by the chaos
injector, the executor and the host's `make deploy`); 401 otherwise. The deployer is on the
internal `control` network (its clients), `deploy-db` (Postgres), `deploy-docker` (its socket
proxy, `socket-proxy-deploy`) and `edge-deployer` (127.0.0.1:8091 only).

Make: `make deploy s=payments tag=1.0.1 [msg=...] [actor=...]`, `make deploys [s=] [since=]`.
