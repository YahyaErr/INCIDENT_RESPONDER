# Queue stalled

> DRAFT - to be verified in drills

The notification queue (Redis list `notifications`) is not consumed: the worker is hung, crashing,
or keeps failing on a job. Orders still succeed; notifications pile up.

## Signs
- `NotifierStalled` (jobs queued, none processed for 2m), then `QueueBacklog`.
- The worker may look healthy (hung) or restart repeatedly (`ServiceRestarted`, `ServiceDown`
  flapping).

## Investigate
- Depth and progress: `redis_key_size{key="notifications"}`,
  `redis_key_size{key="notifications:processing"}` (jobs taken but not finished; normally 0-1),
  `time() - last_job_processed_timestamp_seconds{service="notifier"}`,
  `rate(jobs_processed_total{service="notifier"}[5m])` by status.
- Hung or crashing: `changes(process_start_time_seconds{service="notifier"}[10m])`, `up`.
- Logs: `{service="notifier"} | json | level=~"error|critical"`; a crash on a specific job shows
  the same payload or order reference in every crash.
- Did anything change: `make deploys s=notifier since=6h`.

## Mitigate
- Hung worker (process up, no progress, no errors): restart the notifier.
- Crash loop on one job: a restart does not help; the job is retried at startup. The job must be
  removed or moved aside without dropping the rest of the queue.
- Never delete the whole queue.

## Escalate when
- The worker crashes on a job (code defect, needs a fix and a way to set the job aside): escalate
  to team-notifier with the payload and the error.
- The backlog does not drain after a restart.
