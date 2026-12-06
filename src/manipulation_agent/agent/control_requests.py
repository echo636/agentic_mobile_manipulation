"""Public command receipts retained across selections in the original work DAG."""
from __future__ import annotations

from .action_outcome import accepted, recorded_request
from .control_review import CONTROLS
from ..runtime.elapsed_clock import elapsed_seconds

FIELD = 'pending_control_requests'
READINGS = 'actor_control_observations'
MEMORY_FIELDS = (FIELD, READINGS)
GUIDANCE = """
A pending control request records your selection and the robot clock at the request. You can write what you saw in your progress notes. To attach a note to a particular request, include its receipt_revision and your observation in update_plan.control_observations.
"""


def receipt(name, arguments, body, previous_revision, before_seconds, active):
    observation = body.get('observation') or {}
    after = observation.get('revision')
    if (name != 'act' or arguments.get('primitive') not in CONTROLS
            or type(previous_revision) is not int or type(arguments.get('revision')) is not int
            or arguments['revision'] != previous_revision
            or type(after) is not int or after != previous_revision + 1
            or observation.get('observation_mode') != 'rgb_only' or not accepted(body)
            or not recorded_request(body.get('effect') or {})):
        return None
    target = arguments.get('target') or {}
    if not isinstance(target.get('image_ref'), str) or not isinstance(target.get('point'), (tuple, list)):
        return None
    if len(target['point']) != 2 or not all(type(x) in (float, int) and 0 <= x <= 1 for x in target['point']):
        return None
    row = {'receipt_revision': after, 'selected_work': active, 'primitive': arguments['primitive'],
           'image_ref': target['image_ref'], 'point': list(target['point'])}
    for key, seconds in (('request_robot_s', before_seconds), ('reply_robot_s', body.get('elapsed_robot_seconds'))):
        if (value := elapsed_seconds(seconds)) is not None:
            row[key] = value
    return row


def context(plan):
    plan = plan or {}
    active = plan.get('execution', {}).get('active')
    result = {}
    rows = plan.get(FIELD, [])
    if rows:
        recent = rows
        if len(rows) > 4:
            # A series of door commands can otherwise push a power request for
            # the selected work out of view, even before the next power command.
            indices = {0, len(rows) - 1}
            last_for_work = {}
            for index, row in enumerate(rows):
                if active is not None and row['selected_work'] == active:
                    family = 'access' if row['primitive'] in ('open', 'close') else 'power'
                    last_for_work[family] = index
            indices.update(last_for_work.values())
            for index in range(len(rows) - 2, 0, -1):
                if len(indices) == 4:
                    break
                indices.add(index)
            recent = [rows[i] for i in sorted(indices)]
        result.update({FIELD: recent, 'pending_request_count': len(rows),
                       'other_ready_work': [n['id'] for n in plan['nodes'] if not n['after'] and n['id'] != active]})
    readings = plan.get(READINGS, [])
    if readings:
        current = next((r for r in reversed(readings) if active is not None and r['selected_work'] == active), None)
        result[READINGS] = [current, readings[-1]] if current and current is not readings[-1] else [readings[-1]]
    return result


def reconcile(plan, reports, observation):
    """Attach the actor's notes to pending requests in the order reported."""
    pending = {row['receipt_revision']: row for row in plan.get(FIELD, [])}
    readings = list(plan.get(READINGS, []))
    for report in reports or ():
        request = pending.pop(report['receipt_revision'], None)
        if request is None:
            continue
        note = {**request, 'actor_observed': report['observed'].strip(),
                'reported_at_revision': (observation or {}).get('revision')}
        if report.get('image_ref'):
            note['observed_image_ref'] = report['image_ref']
        readings.append(note)
    return {FIELD: list(pending.values()), READINGS: readings}


def update_tool(spec):
    if spec['name'] != 'update_plan':
        return spec
    item = {'type': 'object', 'additionalProperties': False,
            'properties': {'receipt_revision': {'type': 'integer'}, 'image_ref': {'type': 'string'},
                           'observed': {'type': 'string', 'minLength': 1}},
            'required': ['receipt_revision', 'observed']}
    schema = spec['inputSchema']
    return {**spec, 'inputSchema': {**schema, 'properties': {
        **schema['properties'], 'control_observations': {'type': 'array', 'items': item,
            'description': 'Optional notes on individual control requests.'}}}}
