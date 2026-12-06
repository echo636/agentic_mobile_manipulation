"""Show the current work and its outstanding return on the robot's public replies."""


GUIDANCE = """
At a scheduled handoff the next action belongs to the selected work. Ground its first feasible step in the current view. Upcoming checks stay on the action replies. You can change work when the scene, travel time or a risk warrants it. The first-look time is an advisor estimate from your command receipt. If you leave an inspection unfinished, save what you saw in partial and select the work to do before checking again. Reporting that work complete can select your pending check; read active in the reply before moving. read_plan keeps the full graph and request history.
"""


def update_returns(previous, plan, partial, edited, *, inline_motor, mode):
    """An actor's unfinished inspection can resume at the next work boundary."""
    before = previous.get('execution', {}).get('active')
    active = plan['execution']['active']
    completed = plan['execution']['completed']
    reported = {entry['id'] for entry in partial}
    ready = {node['id'] for node in plan['nodes'] if not node['after']}
    reached = []
    for row in plan.get('revisits', ()):
        check = row['check']
        if not row.get('handoff_request'):
            continue
        if before == check and check in reported:
            row['recheck'] = {}
        if 'recheck' not in row:
            continue
        cue = row['recheck']
        milestone = cue.get('after_work')
        if milestone and (milestone in completed or milestone in edited
                          or before == milestone and active != milestone):
            row['recheck'] = {'due': True}
            if before == milestone and milestone in completed and milestone not in edited and check in ready:
                reached.append({'start': row['start'], 'check': check, 'after_work': milestone})
        elif not cue and active and active not in (check, row['start']):
            row['recheck'] = {'after_work': active}
    if len(reached) == 1:
        from .work_revisits import inspection_return
        checks = {row['check'] for row in plan['revisits']}
        return inspection_return(plan, reached[0], checks, mode, inline_motor=inline_motor)
    return {}


def _return_cue(row, offer, active, nodes, notes):
    check = row['check']
    cue = {'check': check}
    if 'recheck' in row:
        milestone = row['recheck'].get('after_work')
        if milestone:
            cue['check_after_work'] = milestone
        else:
            cue['inspection'] = 'in_progress' if active == check else 'pending'
        due = row['recheck'].get('due', False)
    else:
        seconds = offer.get('estimated_seconds_until_first_look')
        due = seconds is not None and seconds <= 0
        if seconds is not None and not due:
            cue['estimated_s_until_first_look'] = seconds
        elif seconds is None:
            cue['look_for'] = row['inspection_evidence']
    if due:
        cue['inspection'] = 'due'
        if nodes[check]['after']:
            cue['open_prerequisites'] = nodes[check]['after']
    if active == check or due:
        note = notes.get(check) if 'recheck' in row else None
        cue['look_for'] = note['remaining'] if note else row['inspection_evidence']
        if note and active == check:
            cue['previously_observed_by_actor'] = note['observed']
    return cue


def public_reply(plan, reply, revision):
    """Condense only overlapping handoff advice, after planning and dispatch have run."""
    if not reply.get('request_handoff'):
        return reply
    execution = plan['execution']
    active = execution.get('active')
    nodes = {node['id']: node for node in plan['nodes']}
    offers = {item['outstanding_check']: item for item in reply['request_handoff']}
    # A declined or ineligible handoff still needs its original alternatives.
    focused = [row for row in plan['revisits'] if row['check'] in offers and
               (active is not None and active in (row['during'], row['check']) or 'recheck' in row
                or row['start'] in execution['completed'])]
    if not focused:
        return reply
    result = dict(reply)
    checks = {row['check'] for row in focused}
    for field, key in (('request_handoff', 'outstanding_check'), ('advisor_revisit_estimates', 'check')):
        kept = [entry for entry in result.pop(field, ()) if entry[key] not in checks]
        if kept:
            result[field] = kept
    upcoming = [_return_cue(row, offers[row['check']], active, nodes, execution.get('partial', {})) for row in focused]
    selection = execution.get('request_selection', {})
    if (selection.get('selected') == active and revision is not None
            and revision == selection.get('receipt_revision') and not any(c.get('inspection') == 'due' for c in upcoming)):
        result['next_action'] = 'Take the first feasible physical step on the selected work. The return check stays pending.'
    result.pop('request_selection', None)
    if active in nodes and not any('inspect_on_return' in item for item in result.get('request_handoff', ())):
        result['selected_work_description'] = nodes[active]['work']
    for cue in upcoming:
        if cue['check'] == active and 'previously_observed_by_actor' in cue:
            # The original node can still describe a first inspection already attempted.
            result['selected_work_description'] = cue.pop('look_for')
            if result.get('inspection_return', {}).get('selected') == active:
                result['next_action'] = ('Inspect the current view for the missing evidence. If needed, change the '
                                         'view or expose the material. Choose another action if the situation requires it.')
    result['upcoming_checks'] = upcoming
    # The complete receipt ledger and remaining graph are available through read_plan.
    relevant = {active} | {row['start'] for row in focused if row['check'] == active}
    receipts = [r for r in result.pop('pending_control_requests', ()) if r['selected_work'] in relevant]
    if receipts:
        result['pending_control_requests'] = receipts
    result.pop('pending_request_count', None)
    if active is not None:
        result.pop('other_ready_work', None)
    related = {row[key] for row in focused for key in ('start', 'during', 'check')}
    if related.intersection(result.get('advisor_continuation', {}).values()):
        result.pop('advisor_continuation')
    return result
