---
version: 1
---
Stage: investigate. Collect the evidence the diagnosis will rest on.

Work from the triage. Check each suspected category and the components around the symptoms:
- what changed, and when, compared with when each symptom started;
- error signatures (which service logs which error, since when, in which version), and one
  trace of a failing request to see where it really fails;
- the signals of the suspected categories (compare_windows against before the incident):
  error ratio, latency, resource use, DB sessions and pools, queue, cache, dependencies;
- whether each affected service is a cause or a victim (who depends on whom: service_catalog).

Record findings as plain statements, each with the evidence ids that show it. Also record what
you checked and ruled out, with evidence. You have at most 15 steps; several tool calls in one
step are fine when they do not depend on each other.
