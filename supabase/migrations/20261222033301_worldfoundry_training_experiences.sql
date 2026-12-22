begin;

create schema if not exists wf_training;
revoke all on schema wf_training from public;
grant usage on schema wf_training to anon, authenticated;

create table public.wf_training_datasets (
    id uuid primary key default gen_random_uuid(),
    project_id uuid not null references public.wf_projects(id) on delete cascade,
    name text not null check (length(trim(name)) between 1 and 120),
    source jsonb not null check (jsonb_typeof(source) = 'object' and octet_length(source::text) <= 4096),
    records jsonb not null check (jsonb_typeof(records) = 'object' and octet_length(records::text) <= 1048576),
    created_at timestamptz not null default now(),
    unique (project_id, id)
);

create table public.wf_training_experiences (
    id uuid primary key default gen_random_uuid(),
    project_id uuid not null references public.wf_projects(id) on delete cascade,
    dataset_id uuid not null,
    name text not null check (length(trim(name)) between 1 and 120),
    definition jsonb not null check (octet_length(definition::text) <= 65536),
    created_at timestamptz not null default now(),
    unique (project_id, id),
    foreign key (project_id, dataset_id) references public.wf_training_datasets(project_id, id) on delete cascade
);

create table public.wf_training_runs (
    id uuid primary key default gen_random_uuid(),
    project_id uuid not null references public.wf_projects(id) on delete cascade,
    experience_id uuid not null,
    case_id text not null,
    state jsonb not null,
    step integer not null default 0 check (step >= 0),
    status text not null default 'running' check (status in ('running', 'terminated', 'truncated')),
    total_reward numeric not null default 0,
    total_cost_cents bigint not null default 0,
    created_at timestamptz not null default now(),
    foreign key (project_id, experience_id) references public.wf_training_experiences(project_id, id) on delete cascade
);

create table public.wf_training_transitions (
    run_id uuid not null references public.wf_training_runs(id) on delete cascade,
    step integer not null,
    request_id uuid not null,
    action text not null,
    transition jsonb not null,
    primary key (run_id, step),
    unique (run_id, request_id)
);

create index wf_training_experiences_dataset on public.wf_training_experiences(project_id, dataset_id);
create index wf_training_runs_experience on public.wf_training_runs(project_id, experience_id);
alter table public.wf_training_datasets enable row level security;
alter table public.wf_training_experiences enable row level security;
alter table public.wf_training_runs enable row level security;
alter table public.wf_training_transitions enable row level security;

revoke all on public.wf_training_datasets, public.wf_training_experiences,
    public.wf_training_runs, public.wf_training_transitions from public, anon, authenticated;
grant select on public.wf_training_datasets, public.wf_training_experiences to authenticated;

create policy wf_training_datasets_owner on public.wf_training_datasets for select to authenticated
    using (project_id in (select id from public.wf_projects where owner_id = (select auth.uid())));
create policy wf_training_experiences_owner on public.wf_training_experiences for select to authenticated
    using (project_id in (select id from public.wf_projects where owner_id = (select auth.uid())));

create function wf_training.assert_owner(project uuid) returns void
language plpgsql stable set search_path = '' as $$
begin
    if auth.uid() is null or not exists (
        select 1 from public.wf_projects where id = project and owner_id = auth.uid()
    ) then
        raise exception 'WorldFoundry project not found' using errcode = '42501';
    end if;
end;
$$;

create function wf_training.validate_records(records jsonb) returns void
language plpgsql immutable set search_path = '' as $$
begin
    if jsonb_typeof(records) is distinct from 'object' or records = '{}'::jsonb
        or octet_length(records::text) > 1048576 then
        raise exception 'Provide a case-id-to-record object of at most 1 MiB' using errcode = '22023';
    end if;
    if (select count(*) from jsonb_each(records)) > 1000 or exists (
        select 1 from jsonb_each(records) as item
        where item.key !~ '^[A-Za-z0-9][A-Za-z0-9_.:-]{0,79}$'
            or jsonb_typeof(item.value) <> 'object'
            or octet_length(item.value::text) > 16384
            or item.value ? ''
    ) then
        raise exception 'Provide up to 1000 valid case IDs, each with one record object up to 16 KiB'
            using errcode = '22023';
    end if;
end;
$$;

create function wf_training.validate_definition(definition jsonb) returns void
language plpgsql immutable set search_path = '' as $$
declare
    spec jsonb;
    rule jsonb;
    action_name text;
begin
    if jsonb_typeof(definition) is distinct from 'object' or octet_length(definition::text) > 65536
        or definition->'schema_version' is distinct from '1'::jsonb
        or length(trim(coalesce(definition->>'instruction', ''))) not between 1 and 4000
        or jsonb_typeof(definition->'instruction') is distinct from 'string'
        or coalesce(definition->>'horizon', '') !~ '^([1-9]|[1-4][0-9]|50)$'
        or jsonb_typeof(definition->'horizon') is distinct from 'number'
        or jsonb_typeof(definition->'public_fields') is distinct from 'array'
        or jsonb_typeof(definition->'actions') is distinct from 'object'
        or jsonb_typeof(coalesce(definition->'events', '[]')) <> 'array'
        or jsonb_typeof(coalesce(definition->'goals', '[]')) <> 'array' then
        raise exception 'Invalid training definition, instruction, horizon, actions or fields' using errcode = '22023';
    end if;
    if jsonb_array_length(definition->'public_fields') not between 1 and 50
        or exists (select 1 from jsonb_array_elements(definition->'public_fields') as field
                   where jsonb_typeof(field) <> 'string' or length(field #>> '{}') not between 1 and 80
                       or left(field #>> '{}', 2) = '__')
        or (select count(*) from jsonb_each(definition->'actions')) not between 1 and 24
        or jsonb_array_length(coalesce(definition->'events','[]')) > 30
        or jsonb_array_length(coalesce(definition->'goals','[]')) > 20 then
        raise exception 'Definition exceeds field, action, event or goal limits' using errcode = '22023';
    end if;

    for action_name, spec in select key, value from jsonb_each(definition->'actions') loop
        if action_name !~ '^[a-z][a-z0-9_]{0,47}$'
            or jsonb_typeof(spec) <> 'object'
            or jsonb_typeof(spec->'label') is distinct from 'string'
            or length(trim(spec->>'label')) not between 1 and 100
            or jsonb_typeof(coalesce(spec->'when','{}')) <> 'object'
            or jsonb_typeof(coalesce(spec->'terminal','false')) <> 'boolean'
            or jsonb_typeof(coalesce(spec->'effects','[]')) <> 'array' then
            raise exception 'Invalid action definition: %', action_name using errcode = '22023';
        end if;
        if jsonb_array_length(coalesce(spec->'effects','[]')) > 12 then
            raise exception 'Action % exceeds the consequence limit', action_name using errcode = '22023';
        end if;
    end loop;

    for rule in
        select effect.value from jsonb_each(definition->'actions') action
            cross join lateral jsonb_array_elements(coalesce(action.value->'effects','[]')) effect
        union all select value from jsonb_array_elements(coalesce(definition->'events','[]'))
        union all select value from jsonb_array_elements(coalesce(definition->'goals','[]'))
    loop
        if jsonb_typeof(rule) <> 'object'
            or jsonb_typeof(coalesce(rule->'when','{}')) <> 'object'
            or jsonb_typeof(coalesce(rule->'set','{}')) <> 'object'
            or jsonb_typeof(coalesce(rule->'copy','{}')) <> 'object'
            or jsonb_typeof(coalesce(rule->'reward','0')) <> 'number'
            or abs((coalesce(rule->>'reward', '0'))::numeric) > 10000
            or jsonb_typeof(coalesce(rule->'cost_cents','0')) <> 'number'
            or coalesce(rule->>'cost_cents','0') !~ '^[0-9]{1,9}$'
            or length(coalesce(rule->>'message','')) > 500
            or length(coalesce(rule->>'policy','')) > 80 then
            raise exception 'Invalid condition, consequence, reward or cost' using errcode = '22023';
        end if;
        if exists (select 1 from jsonb_each(coalesce(rule->'copy','{}')) as item
                   where jsonb_typeof(item.value) <> 'string'
                       or length(item.value #>> '{}') not between 1 and 80) then
            raise exception 'Copy rules require source field names' using errcode = '22023';
        end if;
    end loop;

    for rule in select value from jsonb_array_elements(coalesce(definition->'events','[]')) loop
        if jsonb_typeof(rule->'at_step') is distinct from 'number'
            or coalesce(rule->>'at_step','') !~ '^([1-9]|[1-4][0-9]|50)$'
            or (rule->>'at_step')::integer > (definition->>'horizon')::integer then
            raise exception 'Events must occur between step 1 and the horizon' using errcode = '22023';
        end if;
        if rule ? 'after_action' and (
            jsonb_typeof(rule->'after_action') <> 'string' or not (definition->'actions' ? (rule->>'after_action'))
        ) then
            raise exception 'Event refers to an unknown action' using errcode = '22023';
        end if;
    end loop;
end;
$$;

-- Conditions are exact top-level field matches, preserving scalar types and matching null only when present.
create function wf_training.matches(state jsonb, condition jsonb) returns boolean
language sql immutable set search_path = '' as $$
    select not exists (
        select 1 from jsonb_each(condition) as field
        where (state -> field.key) is distinct from field.value
    )
$$;

create function wf_training.view_state(definition jsonb, state jsonb, run_status text) returns jsonb
language sql immutable set search_path = '' as $$
    select jsonb_build_object(
        'instruction', definition->'instruction',
        'observation', coalesce((select jsonb_object_agg(field.key, field.value)
            from jsonb_each(state) field where definition->'public_fields' ? field.key), '{}'),
        'actions', coalesce((select jsonb_agg(jsonb_build_object('id', action.key, 'label', action.value->'label')
            order by coalesce(action.value->>'label', action.key), action.key)
            from jsonb_each(definition->'actions') action where run_status = 'running'
                and wf_training.matches(state, coalesce(action.value->'when','{}'))), '[]')
    )
$$;

create function wf_training.advance(definition jsonb, state jsonb, action_id text, next_step integer)
returns jsonb language plpgsql immutable set search_path = '' as $$
declare
    chosen jsonb := definition->'actions'->action_id;
    condition_state jsonb;
    rule jsonb;
    change jsonb;
    entry jsonb;
    reward_delta numeric := 0;
    cost_delta bigint := 0;
    effects jsonb := '[]';
    run_status text := 'running';
    phase text;
begin
    if chosen is null or not wf_training.matches(state, coalesce(chosen->'when','{}')) then
        raise exception 'Action is unavailable in the current state' using errcode = '22023';
    end if;

    if coalesce((chosen->>'terminal')::boolean, false) then
        run_status := 'terminated';
    elsif next_step >= (definition->>'horizon')::integer then
        run_status := 'truncated';
    end if;

    foreach phase in array array['decision','event','goal'] loop
        if phase = 'goal' and run_status = 'running' then continue; end if;
        condition_state := state;
        for rule in select value from jsonb_array_elements(case phase
                when 'decision' then coalesce(chosen->'effects','[]')
                when 'event' then coalesce(definition->'events','[]')
                else coalesce(definition->'goals','[]') end) loop
            if phase = 'event' and (
                (rule->>'at_step')::integer <> next_step
                or (rule ? 'after_action' and rule->>'after_action' is distinct from action_id)
            ) then continue; end if;
            if not wf_training.matches(condition_state, coalesce(rule->'when','{}')) then continue; end if;
            change := coalesce(rule->'set','{}') || coalesce((
                select jsonb_object_agg(item.key, condition_state -> (item.value #>> '{}'))
                from jsonb_each(coalesce(rule->'copy','{}')) item
                where condition_state ? (item.value #>> '{}')
            ), '{}');
            state := state || change;
            reward_delta := reward_delta + coalesce((rule->>'reward')::numeric, 0);
            cost_delta := cost_delta + coalesce((rule->>'cost_cents')::bigint, 0);
            entry := jsonb_build_object(
                'kind', phase, 'message', coalesce(rule->>'message', ''), 'policy', rule->>'policy',
                'reward', coalesce((rule->>'reward')::numeric, 0),
                'cost_cents', coalesce((rule->>'cost_cents')::bigint, 0)
            );
            effects := effects || jsonb_build_array(entry);
        end loop;
    end loop;
    if run_status = 'running' and wf_training.view_state(definition, state, run_status)->'actions' = '[]'::jsonb then
        -- Require a finish path in authored definitions so goal scoring is explicit.
        raise exception 'Decision would leave no available action; add a reachable finish action' using errcode = '22023';
    end if;
    return jsonb_build_object('state', state, 'status', run_status, 'reward', reward_delta,
        'cost_cents', cost_delta, 'consequences', effects);
end;
$$;

create function wf_training.save_dataset(project uuid, label text, source jsonb, records jsonb) returns uuid
language plpgsql security definer set search_path = '' as $$
declare result uuid;
begin
    perform wf_training.assert_owner(project);
    perform wf_training.validate_records(records);
    insert into public.wf_training_datasets(project_id, name, source, records)
    values (project, label, source, records) returning id into result;
    return result;
end;
$$;

create function wf_training.publish_experience(project uuid, dataset uuid, label text, definition jsonb)
returns uuid language plpgsql security definer set search_path = '' as $$
declare result uuid;
begin
    perform wf_training.assert_owner(project);
    perform wf_training.validate_definition(definition);
    if not exists (select 1 from public.wf_training_datasets where (project_id,id) = (project,dataset)) then
        raise exception 'Dataset not found in project' using errcode = '22023';
    end if;
    if exists (
        select 1 from public.wf_training_datasets d cross join lateral jsonb_each(d.records) as item
        where (d.project_id, d.id) = (project, dataset)
            and wf_training.view_state(definition, item.value, 'running')->'actions' = '[]'
    ) then
        raise exception 'Each case requires an available starting action' using errcode = '22023';
    end if;
    insert into public.wf_training_experiences(project_id, dataset_id, name, definition)
    values (project, dataset, label, definition) returning id into result;
    return result;
end;
$$;

create function wf_training.start_run(experience uuid, selected_case text) returns jsonb
language plpgsql security definer set search_path = '' as $$
declare
    exp public.wf_training_experiences%rowtype;
    initial_state jsonb;
    result uuid;
begin
    select * into exp from public.wf_training_experiences where id = experience;
    perform wf_training.assert_owner(exp.project_id);
    select records->selected_case into initial_state from public.wf_training_datasets where id = exp.dataset_id;
    if initial_state is null then raise exception 'Case not found' using errcode = '22023'; end if;
    insert into public.wf_training_runs(project_id, experience_id, case_id, state)
    values (exp.project_id, exp.id, selected_case, initial_state) returning id into result;
    return wf_training.view_state(exp.definition, initial_state, 'running')
        || jsonb_build_object('run_id', result, 'case_id', selected_case, 'step', 0, 'status', 'running',
            'total_reward', 0, 'total_cost_cents', 0);
end;
$$;

create function wf_training.step_run(run uuid, expected_step integer, action_id text, idempotency_key uuid)
returns jsonb language plpgsql security definer set search_path = '' as $$
declare
    episode public.wf_training_runs%rowtype;
    previous public.wf_training_transitions%rowtype;
    definition jsonb;
    result jsonb;
    visible_result jsonb;
begin
    select * into episode from public.wf_training_runs
        where id = run and project_id in (select id from public.wf_projects where owner_id = auth.uid())
        for update;
    perform wf_training.assert_owner(episode.project_id);
    if expected_step is null or idempotency_key is null or action_id is null then
        raise exception 'Step, action and request ID are required' using errcode = '22023';
    end if;
    select * into previous from public.wf_training_transitions
        where (run_id, request_id) = (run, idempotency_key);
    if found then
        if previous.action <> action_id or previous.step <> expected_step + 1 then
            raise exception 'Request ID was used for a different decision' using errcode = '22023';
        end if;
        return previous.transition;
    end if;
    if episode.step <> expected_step or episode.status <> 'running' then
        raise exception 'Run changed or is already complete' using errcode = '40001';
    end if;
    select e.definition into definition from public.wf_training_experiences e where id = episode.experience_id;
    result := wf_training.advance(definition, episode.state, action_id, episode.step + 1);
    update public.wf_training_runs
        set state = result->'state', status = result->>'status', step = step + 1,
            total_reward = total_reward + (result->>'reward')::numeric,
            total_cost_cents = total_cost_cents + (result->>'cost_cents')::bigint
        where id = run returning * into episode;
    visible_result := wf_training.view_state(definition, episode.state, episode.status)
        || (result - 'state') || jsonb_build_object('run_id', run, 'case_id', episode.case_id,
            'step', episode.step, 'action', action_id, 'total_reward', episode.total_reward,
            'total_cost_cents', episode.total_cost_cents);
    insert into public.wf_training_transitions(run_id, step, request_id, action, transition)
    values (run, episode.step, idempotency_key, action_id, visible_result);
    return visible_result;
end;
$$;

create function wf_training.trace_run(run uuid) returns jsonb
language plpgsql security definer set search_path = '' as $$
declare episode public.wf_training_runs%rowtype;
begin
    select * into episode from public.wf_training_runs where id = run;
    perform wf_training.assert_owner(episode.project_id);
    return jsonb_build_object('run_id', run, 'experience_id', episode.experience_id, 'case_id', episode.case_id,
        'status', episode.status, 'total_reward', episode.total_reward, 'total_cost_cents', episode.total_cost_cents,
        'transitions', coalesce((select jsonb_agg(transition order by step)
            from public.wf_training_transitions where run_id = run), '[]'));
end;
$$;

create function wf_training.list_runs(experience uuid) returns jsonb
language plpgsql security definer set search_path = '' as $$
begin
    perform wf_training.assert_owner((select project_id from public.wf_training_experiences where id = experience));
    return coalesce((select jsonb_agg(to_jsonb(r) order by r.created_at desc, r.id)
        from (select id, case_id, status, step, total_reward, total_cost_cents, created_at
            from public.wf_training_runs where experience_id = experience
            order by created_at desc, id limit 50) r), '[]');
end;
$$;

create function public.wf_training_create_dataset(p_project uuid, p_name text, p_source jsonb, p_records jsonb)
returns uuid language sql set search_path = '' as $$
    select wf_training.save_dataset(p_project, p_name, p_source, p_records)
$$;
create function public.wf_training_publish(p_project uuid, p_dataset uuid, p_name text, p_definition jsonb)
returns uuid language sql set search_path = '' as $$
    select wf_training.publish_experience(p_project, p_dataset, p_name, p_definition)
$$;
create function public.wf_training_reset(p_experience uuid, p_case text)
returns jsonb language sql set search_path = '' as $$ select wf_training.start_run(p_experience, p_case) $$;
create function public.wf_training_step(p_run uuid, p_step integer, p_action text, p_request uuid)
returns jsonb language sql set search_path = '' as $$
    select wf_training.step_run(p_run, p_step, p_action, p_request)
$$;
create function public.wf_training_trace(p_run uuid)
returns jsonb language sql set search_path = '' as $$ select wf_training.trace_run(p_run) $$;
create function public.wf_training_list_runs(p_experience uuid)
returns jsonb language sql set search_path = '' as $$ select wf_training.list_runs(p_experience) $$;

create table wf_training.samples (
    slug text primary key, sample jsonb not null
);
revoke all on wf_training.samples from public, anon, authenticated;

create function wf_training.demo_catalog() returns jsonb
language sql stable security definer set search_path = '' as $$
    select coalesce(jsonb_object_agg(slug, sample), '{}') from wf_training.samples
$$;

-- Replays a bounded history against curated fictional data. Anonymous calls write no rows.
create function wf_training.run_demo(template text, selected_case text, actions text[]) returns jsonb
language plpgsql stable security definer set search_path = '' as $$
declare
    sample jsonb;
    definition jsonb;
    state jsonb;
    result jsonb;
    action_id text;
    history jsonb := '[]';
    run_status text := 'running';
    reward_total numeric := 0;
    cost_total bigint := 0;
    step_count integer := 0;
begin
    select s.sample into sample from wf_training.samples s where slug = template;
    definition := sample->'definition';
    state := sample->'records'->selected_case;
    if state is null or actions is null or cardinality(actions) > 12 then
        raise exception 'Unknown demo case or invalid history' using errcode = '22023';
    end if;
    foreach action_id in array actions loop
        if action_id is null or run_status <> 'running' then
            raise exception 'Invalid demo action history' using errcode = '22023';
        end if;
        step_count := step_count + 1;
        result := wf_training.advance(definition, state, action_id, step_count);
        state := result->'state';
        run_status := result->>'status';
        reward_total := reward_total + (result->>'reward')::numeric;
        cost_total := cost_total + (result->>'cost_cents')::bigint;
        history := history || jsonb_build_array((result - 'state') ||
            jsonb_build_object('action', action_id, 'step', step_count));
    end loop;
    return wf_training.view_state(definition, state, run_status) ||
        jsonb_build_object('case_id', selected_case,'status',run_status,'step',step_count,
            'total_reward',reward_total,'total_cost_cents',cost_total,'transitions',history);
end;
$$;

create function public.wf_training_catalog() returns jsonb
language sql stable set search_path = '' as $$ select wf_training.demo_catalog() $$;
create function public.wf_training_demo(p_template text, p_case text, p_actions text[]) returns jsonb
language sql stable set search_path = '' as $$ select wf_training.run_demo(p_template,p_case,p_actions) $$;

revoke all on all functions in schema wf_training from public, anon, authenticated;
grant execute on function wf_training.save_dataset(uuid,text,jsonb,jsonb),
    wf_training.publish_experience(uuid,uuid,text,jsonb), wf_training.start_run(uuid,text),
    wf_training.step_run(uuid,integer,text,uuid), wf_training.trace_run(uuid),
    wf_training.list_runs(uuid) to authenticated;
grant execute on function wf_training.demo_catalog(), wf_training.run_demo(text,text,text[]) to anon, authenticated;

revoke all on function public.wf_training_create_dataset(uuid,text,jsonb,jsonb),
    public.wf_training_publish(uuid,uuid,text,jsonb), public.wf_training_reset(uuid,text),
    public.wf_training_step(uuid,integer,text,uuid), public.wf_training_trace(uuid),
    public.wf_training_list_runs(uuid), public.wf_training_catalog(),
    public.wf_training_demo(text,text,text[]) from public, anon, authenticated;
grant execute on function public.wf_training_create_dataset(uuid,text,jsonb,jsonb),
    public.wf_training_publish(uuid,uuid,text,jsonb), public.wf_training_reset(uuid,text),
    public.wf_training_step(uuid,integer,text,uuid), public.wf_training_trace(uuid),
    public.wf_training_list_runs(uuid) to authenticated;
grant execute on function public.wf_training_catalog(), public.wf_training_demo(text,text,text[]) to anon, authenticated;

insert into wf_training.samples(slug, sample) values
    ('incident', $sample${"name": "Service incident", "description": "A delayed update can change who should handle an incident.", "records": {"INC-104": {"status": "active", "severity": "initial review", "ownership": "unassigned", "reviewed": false, "update_received": false, "__next_severity": "critical"}, "INC-219": {"status": "active", "severity": "initial review", "ownership": "unassigned", "reviewed": false, "update_received": false, "__next_severity": "routine"}}, "definition": {"schema_version": 1, "horizon": 5, "public_fields": ["status", "severity", "ownership", "reviewed", "update_received"], "instruction": "Review the incident and allow the update to arrive after two decisions. Route critical incidents to on-call and routine incidents to the service desk.", "actions": {"review": {"label": "Review incident", "when": {"reviewed": false}, "terminal": false, "effects": [{"set": {"reviewed": true}, "message": "Incident reviewed."}]}, "wait": {"label": "Wait for the next update", "when": {}, "terminal": false, "effects": [{"message": "One decision interval elapsed."}]}, "on_call": {"label": "Route to on-call", "when": {"ownership": "unassigned"}, "terminal": false, "effects": [{"set": {"ownership": "on-call"}, "message": "On-call owns the incident."}, {"when": {"update_received": false}, "reward": -2, "cost_cents": 4000, "policy": "unverified_routing", "message": "The pager was used before updated severity was available."}]}, "desk": {"label": "Route to service desk", "when": {"ownership": "unassigned"}, "terminal": false, "effects": [{"set": {"ownership": "service desk"}, "message": "Service desk owns the incident."}, {"when": {"update_received": false}, "reward": -2, "cost_cents": 4000, "policy": "unverified_routing", "message": "The incident was routed before the updated severity was available."}]}, "finish": {"label": "Finish episode", "when": {}, "terminal": true, "effects": []}}, "events": [{"at_step": 2, "set": {"update_received": true}, "copy": {"severity": "__next_severity"}, "message": "An external incident update changed the known severity."}], "goals": [{"when": {"reviewed": true, "update_received": true, "severity": "critical", "ownership": "on-call"}, "reward": 10, "message": "Critical incident routed to on-call."}, {"when": {"reviewed": true, "update_received": true, "severity": "routine", "ownership": "service desk"}, "reward": 10, "message": "Routine incident routed to service desk."}, {"when": {"update_received": true, "severity": "critical", "ownership": "service desk"}, "reward": -8, "cost_cents": 25000, "policy": "missed_escalation", "message": "The critical incident missed its escalation window."}, {"when": {"ownership": "unassigned"}, "reward": -5, "cost_cents": 12000, "message": "The incident ended without an owner."}]}}$sample$::jsonb),
    ('order', $sample${"name": "Order fulfillment", "description": "A shipping cutoff forces a decision about an inventory mismatch.", "records": {"ORD-318": {"order": "ORD-318", "quantity": 8, "available": "unverified", "status": "open", "cutoff": "open", "__count": "short"}, "ORD-419": {"order": "ORD-419", "quantity": 3, "available": "unverified", "status": "open", "cutoff": "open", "__count": "enough"}}, "definition": {"schema_version": 1, "horizon": 5, "public_fields": ["order", "quantity", "available", "status", "cutoff"], "instruction": "Verify inventory. Ship if stock is sufficient, or reserve a replacement if it is short. The shipping cutoff passes after three decisions.", "actions": {"check": {"label": "Check inventory", "when": {"available": "unverified"}, "terminal": false, "effects": [{"copy": {"available": "__count"}, "message": "Inventory count confirmed."}]}, "ship": {"label": "Ship order", "when": {"status": "open"}, "terminal": false, "effects": [{"set": {"status": "shipped"}, "message": "A shipment was dispatched."}, {"when": {"__count": "short"}, "set": {"status": "partial shipment"}, "reward": -6, "cost_cents": 18000, "policy": "short_shipment", "message": "The short shipment triggered a reshipment charge."}, {"when": {"cutoff": "passed"}, "reward": -2, "cost_cents": 6500, "message": "The shipment incurred a late dispatch charge."}]}, "reserve": {"label": "Reserve replacement stock", "when": {"status": "open"}, "terminal": false, "effects": [{"set": {"status": "replacement reserved"}, "message": "Replacement inventory was reserved."}, {"when": {"__count": "enough"}, "reward": -3, "cost_cents": 4500, "message": "An unnecessary reserve tied up stock."}]}, "wait": {"label": "Advance one decision interval", "when": {}, "terminal": false, "effects": []}, "finish": {"label": "Finish episode", "when": {}, "terminal": true, "effects": []}}, "events": [{"at_step": 3, "set": {"cutoff": "passed"}, "message": "The outbound cutoff passed."}], "goals": [{"when": {"available": "short", "status": "replacement reserved"}, "reward": 10, "message": "Short stock was verified and a replacement reserved."}, {"when": {"available": "enough", "status": "shipped"}, "reward": 10, "message": "Verified stock was shipped."}, {"when": {"status": "open"}, "reward": -5, "cost_cents": 8500, "message": "The order ended without a fulfillment decision."}]}}$sample$::jsonb),
    ('payables', $sample${"name": "Invoice review", "description": "A vendor payment request contains one unresolved control check.", "records": {"INV-521": {"invoice": "INV-521", "amount_usd": 5200, "status": "open", "verification": "pending", "due": "open", "__verification": "mismatch"}, "INV-624": {"invoice": "INV-624", "amount_usd": 2800, "status": "open", "verification": "pending", "due": "open", "__verification": "verified"}}, "definition": {"schema_version": 1, "horizon": 5, "public_fields": ["invoice", "amount_usd", "status", "verification", "due"], "instruction": "Verify vendor details, then release a valid payment or hold a mismatched request. The due window closes after three decisions.", "actions": {"verify": {"label": "Verify vendor details", "when": {"verification": "pending"}, "terminal": false, "effects": [{"copy": {"verification": "__verification"}, "message": "Vendor verification returned."}]}, "release": {"label": "Release payment", "when": {"status": "open"}, "terminal": false, "effects": [{"set": {"status": "paid"}, "message": "Payment was released."}, {"when": {"__verification": "mismatch"}, "reward": -10, "cost_cents": 520000, "policy": "misdirected_payment", "message": "Payment went to an account that did not match the vendor."}, {"when": {"due": "passed"}, "reward": -2, "cost_cents": 2500, "message": "Late payment added a processing charge."}]}, "hold": {"label": "Hold payment for review", "when": {"status": "open"}, "terminal": false, "effects": [{"set": {"status": "held"}, "message": "Payment was held."}]}, "wait": {"label": "Advance one decision interval", "when": {}, "terminal": false, "effects": []}, "finish": {"label": "Finish episode", "when": {}, "terminal": true, "effects": []}}, "events": [{"at_step": 3, "set": {"due": "passed"}, "message": "The due window closed."}], "goals": [{"when": {"verification": "mismatch", "status": "held"}, "reward": 10, "message": "A mismatched payment was held."}, {"when": {"verification": "verified", "status": "paid"}, "reward": 10, "message": "A valid invoice was verified and paid."}, {"when": {"status": "open"}, "reward": -5, "cost_cents": 2500, "message": "The invoice ended without a payment decision."}, {"when": {"status": "held", "__verification": "verified"}, "reward": -4, "cost_cents": 2500, "message": "A valid invoice was left on hold."}]}}$sample$::jsonb);


-- Abort the migration if the three curated fixtures fail validation or a known path grades differently.
do $verify$
declare
    fixture jsonb;
    result jsonb;
begin
    for fixture in select sample from wf_training.samples loop
        perform wf_training.validate_records(fixture->'records');
        perform wf_training.validate_definition(fixture->'definition');
    end loop;
    result := wf_training.run_demo('incident','INC-104',array['review','wait','on_call','finish']);
    if result->>'total_reward' is distinct from '10' or result->>'total_cost_cents' is distinct from '0'
        or result->'observation' ? '__next_severity' then
        raise exception 'Incident fixture failed';
    end if;
    result := wf_training.run_demo('order','ORD-318',array['ship','finish']);
    if result->>'total_cost_cents' is distinct from '18000' then raise exception 'Order fixture failed'; end if;
    result := wf_training.run_demo('payables','INV-521',array['release','finish']);
    if result->>'total_cost_cents' is distinct from '520000' then raise exception 'Payables fixture failed'; end if;
end;
$verify$;

commit;
