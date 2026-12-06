"""Carry the advisor's proposed work order through actor selections."""
from graphlib import TopologicalSorter


def revise(plan, current, edits, removals):
    segment = current.get('advisor_segment', [])
    previous = {node['id']: node for node in current['nodes']}
    changed = set(removals) | {key for key, node in edits.items() if previous.get(key) != node}
    if not segment or not changed:
        return
    # Completed prerequisites disappear from the remaining graph. If the actor
    # reopens one, its old downstream edges can no longer be recovered here.
    end = next((i for i, key in enumerate(segment) if key in changed and key not in previous), len(segment))
    parents = {key: node['after'] for key, node in previous.items()}
    for key in TopologicalSorter(parents).static_order():
        if changed.intersection(parents[key]):
            changed.add(key)
    plan['advisor_segment'] = [key for key in segment[:end] if key not in changed]


def context(plan, *, request_handoff=False):
    segment = plan.get('advisor_segment', ())
    if not segment:
        return {}
    remaining = {node['id']: node for node in plan['nodes']}
    active = plan.get('execution', {}).get('active')
    candidate = next((remaining[key] for key in segment if key in remaining and key != active), None)
    if candidate is None or any(key != active for key in candidate['after']):
        return {}
    # The handoff already names this pending start as the return work and gives
    # the time of the earlier request. A second bare start cue loses that distinction.
    if request_handoff and any(row['start'] == candidate['id'] and row.get('handoff_request')
                               and row['check'] in remaining for row in plan.get('revisits', ())):
        return {}
    when = 'after_current_if_completed' if active else 'ready_now'
    return {'advisor_continuation': {when: candidate['id']}}


def choose_ready_work(plan, previous_active):
    """Choose other ready work after an actor parks its current node."""
    execution = plan['execution']
    pending = set(execution.get('partial', ())) | {previous_active}
    for row in plan.get('revisits', ()):
        if row.get('handoff_request') or row['start'] in plan.get('reported_revisit_starts', {}):
            pending.update((row['start'], row['check']))
    available = {n['id']: n for n in plan['nodes'] if not n['after'] and n['id'] not in pending}
    if not available:
        return None
    ranked = next((key for key in plan.get('advisor_segment', ()) if key in available), None)
    node = available[ranked] if ranked is not None else next(iter(available.values()))
    return {'id': node['id'], 'work': node['work'], 'from': previous_active,
            'order': 'advisor_segment' if ranked is not None else 'remaining_graph'}


COLD_OPENING = 'After initialize, use plan_task for a remaining-work DAG, then update_plan to select the work you will execute.'
HANDOFF_OPENING = ('On the first initialize of a new episode, use plan_task to obtain the DAG and update_plan to select work. '
                   'If initialize returns saved_work_handoff, you already have the running DAG. '
                   'When it has an active node, use the current view and its saved observations to take the next feasible action. '
                   'Consult the advisor again if new observations require a different method.')
