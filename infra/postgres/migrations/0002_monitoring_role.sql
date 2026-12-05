-- Read-only role for postgres_exporter. Password comes from MONITORING_PASSWORD (.env),
-- passed in by migrate.sh as the psql variable :monitoring_password.
do $$
begin
    if not exists (select from pg_roles where rolname = 'monitoring') then
        create role monitoring login;
    end if;
end
$$;
alter role monitoring with login password :'monitoring_password';
grant pg_monitor to monitoring;
