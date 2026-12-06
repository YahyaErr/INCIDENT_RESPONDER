# notifier

Lifespan background worker on the Redis list `notifications`, reliable-queue style: `BLMOVE` to
`notifications:processing`, handle (50ms send + insert a `notifications` row), then `LREM`. Jobs
left in `processing` by a dead process are requeued at startup. If the worker task dies, the
process exits (code 1) so Docker restarts it. Serves `/health` and `/ready`.
