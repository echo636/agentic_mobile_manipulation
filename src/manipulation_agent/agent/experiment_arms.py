"""Matched controller and MCP defaults for the four planning/memory comparisons."""

ARMS = ('base', 'dag', 'memory', 'dag-memory')


def controller_defaults(arm):
    dag = arm in ('dag', 'dag-memory')
    memory = arm in ('memory', 'dag-memory')
    return dict(agent_profile='basic-skills', rgb_reference_review=True, action_feedback='evidence',
                timeout=0, work_boundary_handoff=False, actor_dag=False, scheduling_mode='none',
                planning_mode='off', automatic_visual_history=False, navigation_progress=False,
                navigation_memory=False, navigation_recovery_advisor=False, navigation_review=False,
                navigation_review_history=False, work_access_review=False, review_repeated_controls=False,
                subagent_review=False, focused_handoff=False, select_request_handoff=False, continue_ready_work=False, handoff_partial_work=False,
                planner_model='gpt-6-astra' if dag else None,
                async_planner=dag, work_checkpoints=dag, work_revisits=dag, start_work_clock=dag,
                request_handoff=dag, return_inspection='offer' if dag else None,
                active_work_reminder=dag, retain_work_dependencies=dag, inline_work_update=dag,
                plan_trip_handoffs=dag, plan_transfer_cost=dag, plan_process_window=dag,
                state_memory='on' if memory else 'off')


def configure_proxy(arm, argv):
    """Set the same visual interface in every arm, and keep all memory on the episode proxy."""
    if not isinstance(argv, list) or not all(isinstance(arg, str) for arg in argv):
        raise ValueError('MCP arguments must be an argv array of strings')
    if not any(arg == 'manipulation_agent.mcp_server' or arg.endswith('mcp_server.py') for arg in argv):
        raise ValueError('A named experiment arm needs the managed manipulation_agent.mcp_server')
    memory = 'on' if arm in ('memory', 'dag-memory') else 'off'
    options = {'--vista-visual-memory': 'on', '--vista-notes': memory, '--failure-memory': memory,
               '--state-memory': memory, '--place-names': memory,
               '--place-return': 'off', '--place-travel': 'off', '--finish-guard': 'off',
               '--finish-evidence': 'off', '--receipt-next-step': 'off', '--stance-repeat-guard': 'off',
               '--click-echo': 'off', '--two-step-select': 'off', '--vista-predict-observe': 'off'}
    # Accept either spelling of a flag, but never publish a mislabeled arm.
    result = []
    i = 0
    while i < len(argv):
        arg = argv[i]
        flag, equals, value = arg.partition('=')
        if flag in options:
            if not equals:
                i += 1
                value = argv[i] if i < len(argv) else None
            if value != options[flag]:
                raise ValueError(f'{flag} must be {options[flag]} for the {arm} arm')
        else:
            result.append(arg)
        i += 1
    for flag, value in options.items():
        result.extend([flag, value])
    return result
