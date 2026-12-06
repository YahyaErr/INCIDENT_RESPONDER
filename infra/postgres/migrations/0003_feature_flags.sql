-- Product feature flags, read by services through common/features.py (5s in-memory cache).
-- Every change is audited by a trigger, whoever makes it (deploy tooling or psql).
-- Set the actor for a change with:  set local app.actor = 'alice';  (default: the DB user)

create table feature_flags (
    name        text primary key,
    enabled     boolean not null default false,
    description text not null,
    owner       text not null,
    updated_at  timestamptz not null default now()
);

create table feature_flag_changes (
    id         bigserial primary key,
    flag       text not null,
    old_value  boolean,
    new_value  boolean,
    actor      text not null,
    changed_at timestamptz not null default now()
);
create index feature_flag_changes_time_idx on feature_flag_changes (changed_at);

create function audit_feature_flag() returns trigger
language plpgsql as $$
declare
    who text := coalesce(nullif(current_setting('app.actor', true), ''), session_user);
begin
    if tg_op = 'INSERT' then
        insert into feature_flag_changes (flag, old_value, new_value, actor)
        values (new.name, null, new.enabled, who);
    elsif tg_op = 'DELETE' then
        insert into feature_flag_changes (flag, old_value, new_value, actor)
        values (old.name, old.enabled, null, who);
        return old;
    elsif new.enabled is distinct from old.enabled then
        new.updated_at := now();
        insert into feature_flag_changes (flag, old_value, new_value, actor)
        values (new.name, old.enabled, new.enabled, who);
    end if;
    return new;
end
$$;

create trigger feature_flags_audit
    before insert or update or delete on feature_flags
    for each row execute function audit_feature_flag();

set local app.actor = 'migrations';
insert into feature_flags (name, enabled, description, owner) values
    ('gift_cards_enabled', false, 'Gift card payments (POST /gift-cards)', 'team-payments');
