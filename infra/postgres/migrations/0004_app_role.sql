-- Services connect as app_rw (not the superuser): DML only, no DDL. Schema changes go through
-- migrations (migrate job, deployer) as the admin user. Password: APP_DB_PASSWORD (.env),
-- passed in by migrate.sh as :app_password.
do $$
begin
    if not exists (select from pg_roles where rolname = 'app_rw') then
        create role app_rw login;
    end if;
end
$$;
alter role app_rw with login password :'app_password';
grant usage on schema public to app_rw;
grant select, insert, update, delete on all tables in schema public to app_rw;
grant usage, select on all sequences in schema public to app_rw;
alter default privileges in schema public grant select, insert, update, delete on tables to app_rw;
alter default privileges in schema public grant usage, select on sequences to app_rw;
revoke all on schema_migrations from app_rw;

-- Connection slots kept free for monitoring when apps exhaust max_connections
-- (postgres runs with reserved_connections=5; superusers have their own 3).
grant pg_use_reserved_connections to monitoring;
