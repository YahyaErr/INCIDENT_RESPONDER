# Bad config change

> DRAFT - to be verified in drills

A configuration value of a service was changed (a URL, a timeout, a pool size, a credential) and
the service now fails or behaves badly, with no new release.

## Signs
- Errors or latency start right after a `config` entry in the change history; `build_info`
  version is unchanged.
- Calls to a dependency fail with connection errors (name resolution, refused) rather than with
  HTTP error codes from the dependency.
- An alert that points at a dependency (e.g. `ProviderErrors`) while the dependency itself is
  healthy for other callers.

## Investigate
- `make deploys s=<svc> since=2h`: config entries show the key and the old/new value (secrets
  masked).
- Outgoing call results by status: `sum by (target, status) (rate(http_client_requests_total{service="<svc>"}[5m]))`.
  `status="error"` means the request never got an HTTP response (DNS, connect, reset);
  `status="timeout"` means it was too slow.
- Error messages: `{service="<svc>", level=~"warning|error"} |~ "(?i)connect|resolve|refused"`.

## Mitigate
- Revert the config key to its previous value (deployer `POST /config`, value from the history).
- A rollback of the release does not help: the config persists across deploys.

## Escalate when
- The previous value is unknown or also fails.
- The change was intentional (e.g. a migration to a new endpoint): escalate to the owning team.
