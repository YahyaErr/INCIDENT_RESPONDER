-- Incident store (Phase 5). Separate from LangGraph's checkpoint tables (created by
-- AsyncPostgresSaver.setup() in the same database): checkpoints are the graph's resumable
-- state, these tables are the human-readable record of what happened.

create table incidents (
    id          text primary key,
    status      text not null check (status in ('queued', 'open', 'awaiting_approval', 'closed')),
    mode        text not null check (mode in ('staged', 'single')),
    t0          timestamptz not null,
    resolved_at timestamptz,
    outcome     text,
    created_at  timestamptz not null default now(),
    closed_at   timestamptz
);
create index incidents_status_idx on incidents (status, created_at);

-- Append-only: seq is assigned per incident under an advisory lock (store.py); triggers refuse
-- UPDATE, DELETE and TRUNCATE.
create table events (
    incident_id text not null references incidents (id),
    seq         int not null check (seq > 0),
    ts          timestamptz not null default clock_timestamp(),
    type        text not null check (type in (
        'alert_received', 'alert_resolved', 'incident_queued', 'incident_started', 'resumed',
        'stage_started', 'llm_call', 'tool_call', 'tool_result', 'stage_output',
        'validation_error', 'guard_decision', 'proposal_created', 'approval_decision',
        'action_result', 'verification_check', 'verification_result', 'escalated',
        'postmortem_written', 'error', 'closed'
    )),
    payload     jsonb not null default '{}'::jsonb,
    unique (incident_id, seq)
);
create index events_type_idx on events (type, ts);

create function events_append_only() returns trigger language plpgsql as $$
begin
    raise exception 'events is append-only (% refused)', tg_op;
end
$$;
create trigger events_no_update_delete before update or delete on events
    for each row execute function events_append_only();
create trigger events_no_truncate before truncate on events
    for each statement execute function events_append_only();

create table proposals (
    id          text primary key,
    incident_id text not null references incidents (id),
    actions     jsonb not null,
    status      text not null default 'pending'
                check (status in ('pending', 'approved', 'rejected', 'timeout')),
    decided_by  text,
    reason      text,
    decided_at  timestamptz,
    created_at  timestamptz not null default now()
);
create index proposals_status_idx on proposals (status, created_at);
