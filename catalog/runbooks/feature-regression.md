# Feature regression (feature flag change)

> DRAFT - to be verified in drills

A product feature flag was turned on (or off) and the code path behind it fails. The release
itself may have been deployed long before and was healthy until the flag changed.

## Signs
- Errors start on one route right after a `feature_flag` entry in the change history; no deploy at
  that moment.
- Often a new route or a new branch of an existing one.

## Investigate
- `make deploys since=2h`: feature flag changes appear with the flag, old/new value and actor.
  Flags per service are listed in catalog/services.yaml (`feature_flags`).
- Which route fails: `sum by (route, status) (rate(http_requests_total{service="<svc>", status=~"5.."}[5m]))`.
- Stack traces: `{service="<svc>", level="error"} | json`.
- Line up: error start vs the flag change time vs the last deploy time.

## Mitigate
- Turn the flag back to its previous value (actor = you, audited). Services pick it up within 5s.
- Prefer this over rolling back the release: the release may carry other healthy changes, and
  the flag is the smaller change.

## Escalate when
- Errors continue with the flag back off: it is not the flag; check bad-deploy.md.
- After mitigation: tell the owning team so they fix the code before turning it on again.
