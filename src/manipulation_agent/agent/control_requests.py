"""Public command receipts retained across selections in the original work DAG."""
from __future__ import annotations

from .control_review import CONTROLS
from ..runtime.elapsed_clock import elapsed_seconds

FIELD = 'pending_control_requests'
GUIDANCE = """
A pending control request records the control you selected and the robot clock at the request. Its physical effect is unresolved. Compare the available views with the expected effect. If a later view resolves it, cite that image and what you saw in update_plan.control_observations. While an effect is uncertain you can keep the request pending, do independent ready work, and return to inspect it. The clock measures time since a request, including any interruptions.
"""


def receipt(name, arguments, body, previous_revision, before_seconds, active):
    observation = body.get('observation') or {}
    after = observation.get('revision')
    if (name != 'act' or arguments.get('primitive') not in CONTROLS
            or type(previous_revision) is not int or type(arguments.get('revision')) is not int
            or arguments['revision'] != previous_revision
            or type(after) is not int or after != previous_revision + 1
            or observation.get('observation_mode') != 'rgb_only' or body.get('ok') is not True
            or (body.get('effect') or {}).get('status') != 'request_processed'):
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
    rows = (plan or {}).get(FIELD, [])
    if not rows:
        return {}
    # Keep the earliest outstanding request visible even through a run of retries.
    recent = rows if len(rows) <= 4 else [rows[0], *rows[-3:]]
    active = plan.get('execution', {}).get('active')
    return {FIELD: recent, 'pending_request_count': len(rows),
            'other_ready_work': [n['id'] for n in plan['nodes'] if not n['after'] and n['id'] != active]}


def resolve(rows, reports, observation):
    """Retire only the cited request. An actor's reading does not change the DAG or the world."""
    if not isinstance(reports, list):
        raise ValueError('control_observations must be a list.')
    frames = {f['image_ref'] for f in (observation or {}).get('images', [])}
    revision = (observation or {}).get('revision')
    outstanding = {row['receipt_revision'] for row in rows}
    resolved = set()
    for report in reports:
        if not isinstance(report, dict):
            raise ValueError('Each control observation must cite a request and current camera image.')
        key = report.get('receipt_revision')
        if (type(key) is not int or key not in outstanding or key in resolved
                or type(revision) is not int or revision < key
                or not isinstance(report.get('image_ref'), str) or report['image_ref'] not in frames
                or not isinstance(report.get('observed'), str) or not report['observed'].strip()):
            raise ValueError('Cite each pending receipt once with a current image and the observed effect or contradiction.')
        resolved.add(key)
    return [row for row in rows if row['receipt_revision'] not in resolved]


def update_tool(spec):
    if spec['name'] != 'update_plan':
        return spec
    item = {'type': 'object', 'additionalProperties': False,
            'properties': {'receipt_revision': {'type': 'integer'}, 'image_ref': {'type': 'string'},
                           'observed': {'type': 'string', 'minLength': 1}},
            'required': ['receipt_revision', 'image_ref', 'observed']}
    schema = spec['inputSchema']
    return {**spec, 'inputSchema': {**schema, 'properties': {
        **schema['properties'], 'control_observations': {'type': 'array', 'items': item,
            'description': 'Optional actor readings resolving previously pending requests in a current camera image.'}}}}
