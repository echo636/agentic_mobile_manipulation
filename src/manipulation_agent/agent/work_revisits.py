"""Advisor estimates for revisiting pending work, anchored to the actor's public report."""
import math

PLANNER_INSTRUCTION = """
For each period of unattended work, link a start node, a later inspection node, and optionally one independent node whose first useful segment and return travel plausibly fit. Consider hand use, setup before departure, and whether inspecting interrupts the process. Give your estimate of the first informative inspection and the plausible completion range in robot seconds after the start. Leave unknown times null. Name observable change relative to a starting observation and a fallback if it is inconclusive. Use stable node IDs. A start may refer to previously reported work when replanning. Use an empty revisits list when nothing needs revisiting.
"""

ACTOR_INSTRUCTION = """
The advisor's revisits link estimated inspection times to independent work in your DAG. The elapsed time shown is measured from your report that the start node was complete. Inspect current evidence at a revisit, compare with the starting observation when needed, and keep unresolved work pending. You choose when to work, return, stop or revise.
"""

_time = {'type': ['number', 'null'], 'minimum': 0}
_fields = {
    'start': {'type': 'string'}, 'check': {'type': 'string'}, 'during': {'type': ['string', 'null']},
    'first_check_s': _time, 'completion_earliest_s': _time, 'completion_latest_s': _time,
    'inspection_evidence': {'type': 'string'},
}
_SCHEMA = {'type': 'array', 'items': {'type': 'object', 'properties': _fields,
                                      'required': list(_fields), 'additionalProperties': False}}


def plan_schema(base):
    return {**base, 'properties': {**base['properties'], 'revisits': _SCHEMA},
            'required': [*base['required'], 'revisits']}


def _reading(value):
    return type(value) in (int, float) and math.isfinite(value) and value >= 0


def install(plan, previous):
    """Keep the usable DAG even when an optional estimate references missing work."""
    nodes = {n['id'] for n in plan['nodes']}
    completed = plan.get('execution', {}).get('completed', {})
    old_anchors = (previous or {}).get('reported_revisit_starts', {})
    checked = set()
    usable = []
    for row in plan.get('revisits', []):
        start, check, during = row['start'], row['check'], row['during']
        if (check not in nodes or check == start or check in checked or
                start not in nodes and start not in completed):
            continue
        cleaned = {**row, 'during': during if during in nodes - {start, check} else None}
        for name in ('first_check_s', 'completion_earliest_s', 'completion_latest_s'):
            if not _reading(row[name]):
                cleaned[name] = None
        low, high = cleaned['completion_earliest_s'], cleaned['completion_latest_s']
        if low is not None and high is not None and high < low:
            cleaned['completion_earliest_s'] = cleaned['completion_latest_s'] = None
        usable.append(cleaned)
        checked.add(check)
    plan['revisits'] = usable
    plan['reported_revisit_starts'] = {r['start']: old_anchors[r['start']] for r in usable
                                       if r['start'] in old_anchors and r['start'] in completed}


def advance(plan, done, edited, clock, revision):
    """Called only on an accepted update. Edits retire obsolete scheduling advice."""
    nodes = {n['id'] for n in plan['nodes']}
    pending = [r for r in plan.get('revisits', []) if r['check'] in nodes
               and r['start'] not in edited and r['check'] not in edited]
    plan['revisits'] = [{**r, 'during': r['during'] if r['during'] in nodes - edited else None}
                        for r in pending]
    starts = {r['start'] for r in pending}
    anchors = {key: v for key, v in plan.get('reported_revisit_starts', {}).items() if key in starts}
    for key in starts.intersection(done):
        anchors[key] = {'revision': revision, 'robot_s': clock if _reading(clock) else None}
    plan['reported_revisit_starts'] = anchors


def context(plan, clock, revision):
    ready = {n['id'] for n in plan['nodes'] if not n['after']}
    execution = plan.get('execution', {})
    rows = []
    for advice in plan.get('revisits', []):
        start = advice['start']
        anchor = plan.get('reported_revisit_starts', {}).get(start)
        if anchor is None and start != execution.get('active') and start not in execution.get('completed', {}):
            continue
        row = dict(advice)
        if row['during'] not in ready:
            row['during'] = None
        row['start_reported'] = start in execution.get('completed', {})
        row['robot_s_since_start_report'] = None
        if (anchor and type(revision) is int and type(anchor['revision']) is int and revision >= anchor['revision']
                and _reading(clock) and _reading(anchor['robot_s']) and clock >= anchor['robot_s']):
            row['robot_s_since_start_report'] = round(clock - anchor['robot_s'], 1)
            if anchor.get('public_start_work_requests'):
                from .start_work_clock import CLOCK_BASIS
                row['public_start_work_requests'] = anchor['public_start_work_requests']
                row['clock_basis'] = CLOCK_BASIS
        rows.append(row)
    return {'advisor_revisit_estimates': rows} if rows else {}
