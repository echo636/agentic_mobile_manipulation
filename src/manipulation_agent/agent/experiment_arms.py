"""Matched actor-side options for experiments with the Jingyi motor."""
ARMS = ('base', 'dag', 'memory', 'dag-memory', 'solver-memory', 'solver-memory-no-notes')


def controller_defaults(arm):
    if arm == 'solver-memory-no-notes':
        return {**controller_defaults('solver-memory'), 'vista_notes': False}
    dag = arm in ('dag', 'dag-memory')
    memory = arm in ('memory', 'dag-memory', 'solver-memory')
    return dict(actor_solver=(arm == 'solver-memory'), agent_profile='basic-skills', rgb_reference_review=True, action_feedback='evidence',
                timeout=0, work_boundary_handoff=False, vista_visual_memory=True,
                vista_notes=memory, state_memory='on' if memory else 'off',
                planner_model='gpt-6-astra' if dag else None, async_planner=dag, actor_dag=False,
                work_checkpoints=dag, work_revisits=dag, start_work_clock=dag,
                request_handoff=dag, return_inspection='offer' if dag else None,
                active_work_reminder=dag, retain_work_dependencies=dag, inline_work_update=dag,
                plan_trip_handoffs=dag, plan_transfer_cost=dag, plan_process_window=dag)
