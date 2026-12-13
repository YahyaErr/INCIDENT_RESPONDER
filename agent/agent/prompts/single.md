---
version: 1
---
Single-pass mode: do triage, investigation, root cause and plan in one stage.

1. Triage: alerts, affected services, severity, what changed.
2. Investigate: error signatures, a failing trace, the signals of the suspected categories
   compared with before the incident, causes versus victims.
3. Root cause: up to three hypotheses with calibrated confidence (0.8+ only when a specific
   change or condition explains the timing and all symptoms), supporting and contradicting
   evidence ids.
4. Plan: the smallest safe fix for the top hypothesis, actions dry-run with check_action.

Plan outcomes, actions and guidance are the same as for the plan stage:
- resolve, mitigate_and_escalate or escalate_only;
- at most 4 actions: restart {service}, rollback {service, tag}, scale {service, replicas},
  set_config {service, key, value}, toggle_flag {flag, enabled}, pg_terminate {pid,
  expected_application_name, expected_backend_start} or {filter_application_name, filter_state,
  filter_min_age_seconds, filter_max_count};
- fix the cause, not the symptom; never change postgres or mock-provider; a rollback across
  release migrations is risky; only propose actions check_action allows.
At most 25 steps.
