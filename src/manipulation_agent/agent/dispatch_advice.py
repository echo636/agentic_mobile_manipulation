"""Ask the DAG advisor for a ready-work choice at a public handoff."""
from __future__ import annotations

import hashlib
import json
import time
import uuid

from ..records import now

GUIDANCE = (
    "Choose the next ready work segment for this single robot using the supplied task, "
    "robot observations and remaining DAG. Consider timing, hand use and travel. Give a "
    "concrete first action and the observation or elapsed-time condition for switching. "
    "If a graph change or further information is needed, say so. The actor selects its "
    "work, can decline advice, and controls every motor command."
)
PAUSE_GUIDANCE = (
    " The actor paused with unfinished work. Check whether its reported obstacle applies "
    "to all ready work. If ending the episode is supported, explain the observation."
)
ACTOR_GUIDANCE = (
    "At this scheduling boundary a work update can return an advisor_dispatch_opinion. "
    "Your selection remains in effect. You may change it in update_plan before moving."
)


def describe_tool(spec):
    if spec['name'] != 'update_plan':
        return spec
    original = 'No planner or robot call is made.'
    return {**spec, 'description': spec['description'].replace(original, ACTOR_GUIDANCE)}


def advise(planner, mode, update, arguments, previously_active):
    """Use an accepted actor update. Return an opinion without changing work or moving."""
    if not update.get('ok') or not update.get('ready') or not planner.observation or not planner.images:
        return None
    ready = update['ready']
    if mode == 'start':
        completed = {entry['id'] for entry in arguments['completed']}
        estimates = update.get('advisor_revisit_estimates', [])
        if (not update.get('active') or len(ready) < 2
                or not any(r['start'] in completed and r['start_reported'] for r in estimates)):
            return None
    elif mode == 'pause':
        if update.get('active') is not None or previously_active is None:
            return None
    else:
        return None

    packet = {'task': planner.instruction, 'pending_dag': update['remaining'],
              'ready_nodes': ready, 'reported_completed': arguments['completed'],
              'advisor_estimates': update.get('advisor_revisit_estimates', []),
              'recent_robot_commands': [{'tool': r['tool'], 'arguments': r['arguments']} for r in planner.feedback],
              'observation': planner.observation}
    if mode == 'pause':
        packet['reason_for_pause'] = arguments['progress']
    if planner.elapsed_robot_seconds is not None:
        packet['elapsed_robot_seconds'] = planner.elapsed_robot_seconds
    content = [{'type': 'input_text', 'text': json.dumps(packet, ensure_ascii=False)}]
    for (_, label), frame in zip(planner.labeled_frames, planner.images, strict=True):
        content.extend([{'type': 'input_text', 'text': label}, {'type': 'input_image',
                        'image_url': f'data:{frame.mimeType};base64,{frame.data}', 'detail': 'original'}])
    content.extend(planner.selection_context)
    options = ['select_ready', 'reassess']
    if mode == 'pause':
        options.append('finish')
    fields = {'decision': {'type': 'string', 'enum': options},
              'node': {'type': ['string', 'null'], 'enum': [*ready, None]},
              'first_action': {'type': 'string'}, 'switch_condition': {'type': 'string'},
              'reason': {'type': 'string'}}
    schema = {'type': 'object', 'additionalProperties': False, 'properties': fields, 'required': list(fields)}
    payload = {'model': planner.model, 'reasoning': {'effort': planner.effort}, 'store': False,
               'instructions': GUIDANCE + (PAUSE_GUIDANCE if mode == 'pause' else ''),
               'input': [{'role': 'user', 'content': content}],
               'text': {'format': {'type': 'json_schema', 'name': 'dispatch_opinion', 'strict': True, 'schema': schema}}}
    ref = {'call_id': str(uuid.uuid4()), 'mode': mode, 'revision': planner.observation['revision'],
           'plan_version': update['version'], 'actor_selection': update['active'], 'ready': ready,
           'request_sha256': hashlib.sha256(json.dumps(payload, sort_keys=True).encode()).hexdigest()}
    planner.events.append({'kind': 'dispatch_advice_request', 'at': now(), **ref})
    start = time.monotonic()
    try:
        response = planner.request(payload)
        answer = json.loads(''.join(p['text'] for m in response['output'] if m.get('type') == 'message'
                                    for p in m['content'] if p.get('type') == 'output_text'))
        if (not isinstance(answer, dict) or set(answer) != set(fields) or answer['decision'] not in options
                or answer['node'] not in [*ready, None] or (answer['decision'] == 'select_ready') != (answer['node'] is not None)
                or any(not isinstance(answer[k], str) or not answer[k].strip()
                       for k in ('first_action', 'switch_condition', 'reason'))):
            raise ValueError('Invalid dispatch advice')
    except (OSError, RuntimeError, ValueError, TypeError, KeyError) as exc:
        planner.events.append({'kind': 'dispatch_advice_error', 'at': now(), 'error_type': type(exc).__name__,
                               'latency_seconds': time.monotonic() - start, **ref})
        return None
    planner.events.append({'kind': 'dispatch_advice_response', 'at': now(), 'advice': answer,
                           'latency_seconds': time.monotonic() - start, 'usage': response.get('usage'), **ref})
    return {'plan_version': ref['plan_version'], 'revision': ref['revision'], **answer}
