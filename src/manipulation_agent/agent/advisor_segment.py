"""Carry the advisor's proposed work order through actor selections."""


def revise(plan, current, edits, removals):
    segment = current.get('advisor_segment', [])
    previous = {node['id']: node for node in current['nodes']}
    changed = set(removals) | {key for key, node in edits.items() if previous.get(key) != node}
    # The advisor chose the suffix assuming the earlier operations still meant the same thing.
    for index, key in enumerate(segment):
        if key in changed:
            plan['advisor_segment'] = segment[:index]
            break


def context(plan):
    segment = plan.get('advisor_segment', ())
    if not segment:
        return {}
    remaining = {node['id']: node for node in plan['nodes']}
    active = plan.get('execution', {}).get('active')
    candidate = next((remaining[key] for key in segment if key in remaining and key != active), None)
    if candidate is None or any(key != active for key in candidate['after']):
        return {}
    when = 'after_current_if_completed' if active else 'ready_now'
    return {'advisor_continuation': {when: candidate['id']}}
