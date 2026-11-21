"""Public command receipts retained across selections in the original work DAG."""
from __future__ import annotations

import json

from .control_review import CONTROLS
from ..runtime.elapsed_clock import elapsed_seconds

FIELD = 'pending_control_requests'
READINGS = 'actor_control_observations'
MEMORY_FIELDS = (FIELD, READINGS)
GUIDANCE = """
A pending control request records the control you selected and the robot clock at the request. Its physical effect is unresolved. Compare the available views with the expected effect. If a camera view from the request or later resolves it, cite that image and what you saw in update_plan.control_observations. Your readings stay in read_plan with the original request and the cited view. While an effect is uncertain you can keep the request pending, do independent ready work, and return to inspect it. The clock measures time since a request, including any interruptions.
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


def record_camera_views(path, observation, reference=None):
    """Index only public image references and their capture revisions after RGB validation."""
    packets = [(observation['revision'], observation['images'])]
    if reference:
        packets.append((reference['revision'], [reference['image']]))
    with path.open('a', encoding='utf-8') as stream:
        for revision, frames in packets:
            refs = [f['image_ref'] for f in frames]
            stream.write(json.dumps([revision, refs]) + '\n')


def _cited_views(observation, reports, history):
    revision = (observation or {}).get('revision')
    views = {f['image_ref']: revision for f in (observation or {}).get('images', [])}
    wanted = {r['image_ref'] for r in reports if isinstance(r, dict) and isinstance(r.get('image_ref'), str)}
    wanted.difference_update(views)
    if wanted and history is not None and history.is_file():
        with history.open(encoding='utf-8') as stream:
            for line in stream:
                try:
                    pair = json.loads(line)
                except ValueError:
                    continue
                if isinstance(pair, list) and len(pair) == 2:
                    captured, refs = pair
                    if type(captured) is not int or not isinstance(refs, list):
                        continue
                    for ref in refs:
                        if not isinstance(ref, str) or ref not in wanted:
                            continue
                        # A reused reference with inconsistent capture times is ambiguous.
                        views[ref] = captured if views.get(ref, captured) == captured else None
    return views


def _reading_revisions(rows, reports, observation, history=None):
    """Retire only the cited request. An actor's reading does not change the DAG or the world."""
    if not isinstance(reports, list):
        raise ValueError('control_observations must be a list.')
    frames = _cited_views(observation, reports, history)
    revision = (observation or {}).get('revision')
    outstanding = {row['receipt_revision'] for row in rows}
    resolved = {}
    for report in reports:
        if not isinstance(report, dict):
            raise ValueError('Each control observation must cite a request and a delivered camera image.')
        key = report.get('receipt_revision')
        ref = report.get('image_ref')
        captured = frames.get(ref) if isinstance(ref, str) else None
        if (type(key) is not int or key not in outstanding or key in resolved
                or type(revision) is not int or type(captured) is not int or not key <= captured <= revision
                or not isinstance(report.get('observed'), str) or not report['observed'].strip()):
            raise ValueError('Cite each pending receipt once with a delivered image captured at or after the request and your observation.')
        resolved[key] = captured
    return resolved


def resolve(rows, reports, observation):
    resolved = _reading_revisions(rows, reports, observation)
    return [row for row in rows if row['receipt_revision'] not in resolved]


def reconcile(plan, reports, observation, history=None):
    """Move cited requests to the actor's observation history in the same plan update."""
    rows = plan.get(FIELD, [])
    resolved = _reading_revisions(rows, reports, observation, history)
    remaining = [row for row in rows if row['receipt_revision'] not in resolved]
    readings = list(plan.get(READINGS, []))
    if reports:
        by_revision = {r['receipt_revision']: r for r in rows}
        for report in reports:
            request = by_revision[report['receipt_revision']]
            captured = resolved[report['receipt_revision']]
            reading = {**request, 'observed_at_revision': captured,
                       'observed_image_ref': report['image_ref'], 'actor_observed': report['observed'].strip()}
            if captured != observation['revision']:
                reading['reported_at_revision'] = observation['revision']
            readings.append(reading)
    return {FIELD: remaining, READINGS: readings}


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
            'description': 'Optional actor readings citing a delivered camera image from the request or later.'}}}}
