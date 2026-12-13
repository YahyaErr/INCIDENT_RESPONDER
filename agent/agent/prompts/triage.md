---
version: 1
---
Stage: triage. Understand what is happening, quickly, before the deeper investigation.

Find out:
- which alerts fire and since when, and which services and users are affected;
- how bad it is (critical: customers fail to order or pay, or data is at risk; warning: degraded
  but working);
- what changed recently;
- which failure categories (runbook names) could explain it.

Use few tool calls (you have at most 5 steps). get_active_alerts, what_changed and
compare_windows are usually enough; read the runbook index if the symptoms are unclear.
Do not try to find the root cause yet.
