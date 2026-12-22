-- Run as the database administrator. Synthetic identities and all writes roll back.
begin;
insert into auth.users(id) values ('5fe2c459-ae1d-4da1-a2c5-33f370193c04'), ('c909e979-98d1-4922-9deb-26123140bc4a');
set local role authenticated;
select set_config('request.jwt.claim.sub','5fe2c459-ae1d-4da1-a2c5-33f370193c04',true);
do $$
declare
    project uuid := gen_random_uuid();
    sample jsonb := public.wf_training_catalog()->'incident';
    dataset uuid;
    experience uuid;
    episode jsonb;
    decision jsonb;
    key uuid := gen_random_uuid();
    run uuid;
    reward_total text;
begin
    insert into public.wf_projects(id, owner_id, name) values (project, auth.uid(), 'WorldFoundry transactional test');
    dataset := public.wf_training_create_dataset(project, 'Sample', '{"kind":"fixture"}', sample->'records');
    experience := public.wf_training_publish(project, dataset, 'Incident', sample->'definition');
    episode := public.wf_training_reset(experience, 'INC-104');
    run := (episode->>'run_id')::uuid;
    if episode->'observation' ? '__next_severity' then raise exception 'Private replay leaked'; end if;
    decision := public.wf_training_step(run, 0, 'review', key);
    if decision is distinct from public.wf_training_step(run, 0, 'review', key) then
        raise exception 'Idempotent retry changed result';
    end if;
    begin
        perform public.wf_training_step(run, 0, 'wait', gen_random_uuid());
        raise exception 'Stale write accepted';
    exception when serialization_failure then null;
    end;
    perform public.wf_training_step(run, 1, 'wait', gen_random_uuid());
    perform public.wf_training_step(run, 2, 'on_call', gen_random_uuid());
    decision := public.wf_training_step(run, 3, 'finish', gen_random_uuid());
    if decision->>'status' is distinct from 'terminated' then raise exception 'Run did not finish'; end if;
    begin
        perform public.wf_training_step(run, 4, 'wait', gen_random_uuid());
        raise exception 'Terminal episode accepted a new action';
    exception when serialization_failure then null;
    end;
    reward_total := public.wf_training_trace(run)->>'total_reward';
    if reward_total is distinct from '10' or jsonb_array_length(public.wf_training_list_runs(experience)) <> 1
        or jsonb_array_length(public.wf_training_trace(run)->'transitions') <> 4 then
        raise exception 'Incorrect trace or reward';
    end if;

    perform set_config('request.jwt.claim.sub','c909e979-98d1-4922-9deb-26123140bc4a',true);
    begin
        perform public.wf_training_trace(run);
        raise exception 'Cross-account trace visible';
    exception when insufficient_privilege then null;
    end;
    begin
        perform public.wf_training_reset(experience, 'INC-104');
        raise exception 'Cross-account experience can be run';
    exception when insufficient_privilege then null;
    end;
    if exists (select 1 from public.wf_training_datasets where id = dataset) then
        raise exception 'Cross-account dataset visible';
    end if;
end;
$$;
reset role;
set local role anon;
do $$
begin
    if public.wf_training_demo('payables','INV-521',array['release','finish'])->>'total_cost_cents'
        is distinct from '520000' then raise exception 'Public simulation failed'; end if;
    if has_function_privilege(current_user,'public.wf_training_reset(uuid,text)','EXECUTE') then
        raise exception 'Anonymous callers can start private episodes';
    end if;
end;
$$;
select 'WorldFoundry checks passed' as status;
rollback;
