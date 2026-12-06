# deployer

Rolls out service releases, config changes and scaling through a restricted Docker socket proxy,
and keeps the change history (SQLite on its own volume, merged with feature flag changes).
Published on 127.0.0.1:8091. See docs/decisions/0003-deployer.md.

- `POST /deploy {service, tag, actor, message}`
- `POST /config {service, key, value, actor, message}` (`value: null` removes the key)
- `POST /scale {service, replicas, actor, message}`
- `GET /deploys?service=&since=` (`since`: ISO-8601 or `30m`, `2h`, `1d`)

Make: `make deploy s=payments tag=1.0.1 [msg=...] [actor=...]`, `make deploys [s=] [since=]`.
