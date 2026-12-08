-- Roles for the responder's tools (Phase 4). Passwords come from secrets/migrate.env, passed in
-- by migrate.sh as psql variables. pg_hba.conf limits which network each role may connect from
-- (inspect-db: responder_read; executor-db: responder_signal, flag_writer).
do $$
begin
    if not exists (select from pg_roles where rolname = 'responder_read') then
        create role responder_read login;
    end if;
    if not exists (select from pg_roles where rolname = 'responder_signal') then
        create role responder_signal login;
    end if;
    if not exists (select from pg_roles where rolname = 'flag_writer') then
        create role flag_writer login;
    end if;
end
$$;

-- Inspector: session and lock statistics of every role (query text included), no table data.
-- No table grants: app_rw's default privileges do not apply to it.
alter role responder_read with login password :'responder_read_password' connection limit 2;
grant pg_read_all_stats to responder_read;

-- Executor pg_terminate. pg_read_all_stats is needed too: without it Postgres hides state and
-- backend_start of other roles' sessions, so the "still the same session" check is impossible.
-- pg_signal_backend cannot signal superuser sessions (Postgres refuses).
alter role responder_signal with login password :'responder_signal_password' connection limit 1;
grant pg_signal_backend to responder_signal;
grant pg_read_all_stats to responder_signal;

-- Both connect when apps have exhausted max_connections (exactly when they are needed). With the
-- exporter they fit in reserved_connections=5: monitoring <=2, responder_read 2, responder_signal 1.
grant pg_use_reserved_connections to responder_read, responder_signal;

-- Executor toggle_flag. The audit trigger is not SECURITY DEFINER, so it inserts the
-- feature_flag_changes row as flag_writer (actor from `set local app.actor`).
alter role flag_writer with login password :'flag_writer_password' connection limit 2;
grant usage on schema public to flag_writer;
grant select, update on feature_flags to flag_writer;
grant insert on feature_flag_changes to flag_writer;
grant usage on sequence feature_flag_changes_id_seq to flag_writer;
