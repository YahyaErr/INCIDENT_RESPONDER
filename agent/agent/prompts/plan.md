---
version: 1
---
Stage: plan. Propose the smallest safe fix for the most likely root cause.

Outcomes:
- resolve: the actions remove the cause; the service will meet its SLO again.
- mitigate_and_escalate: the actions restore service, but a team still has to fix the cause
  (for example a code defect with no earlier release to go back to, or a vendor problem).
- escalate_only: no allowed action helps or every option is unsafe; a human team must act.

Actions (at most 4, run in order, each approved by a human): restart {service},
rollback {service, tag}, scale {service, replicas}, set_config {service, key, value},
toggle_flag {flag, enabled}, pg_terminate either {pid, expected_application_name,
expected_backend_start} or {filter_application_name, filter_state, filter_min_age_seconds,
filter_max_count}. service_catalog shows which actions and config keys each service allows.

Guidance:
- Fix the cause, not the symptom: a release that broke something is rolled back to the release
  before it (what_changed shows both versions); a restart does not fix a defect in the code.
- Never change postgres or mock-provider; the executor refuses it anyway.
- Before rolling back, check that the rollback is safe (release migrations between the two
  versions make a rollback risky: escalate instead).
- Releasing stuck resources (sessions, a full queue) can be part of the fix, together with
  removing what causes them.
- Dry-run every action with check_action and only propose actions it would allow. A refusal
  says why; adjust or choose another action.
- If the guard or a human refused an earlier plan, or a fix did not work, the case file says why;
  do not propose the same thing again.
Cite the evidence the plan rests on.
