# orders release migrations

`<release>/*.sql` ship inside the orders image at `/app/migrations/`. When a release is
deployed, the deployer applies every file from release directories up to and including the
deployed tag that is not yet in `schema_migrations` (recorded as `orders/<release>/<file>`).
Baseline schema migrations live in infra/postgres/migrations (applied by the `migrate` job).
