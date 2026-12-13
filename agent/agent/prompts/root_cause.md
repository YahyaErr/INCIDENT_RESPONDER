---
version: 1
---
Stage: root cause. Rank up to three hypotheses for the cause, highest confidence first.

Each hypothesis names the service where the cause is, the failure category (a runbook name),
the mechanism (how the cause produces every symptom seen), the trigger (the change or event that
started it, or "unknown"), a confidence between 0 and 1, the evidence ids that support it, the
evidence ids that speak against it, and the one check that would best tell it apart from the
next hypothesis.

Calibrate confidence:
- 0.8 or more only when a specific change or condition explains the timing and all symptoms,
  and nothing contradicts it;
- around 0.5 when it fits but another explanation fits as well;
- below 0.3 for possibilities you could not rule out.
The cause is not the symptom: "orders returns 500" is a symptom; what makes it return 500 is the
cause. You may run a few targeted reads (at most 6 steps) before answering.
