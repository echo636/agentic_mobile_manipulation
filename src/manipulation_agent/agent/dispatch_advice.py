"""Ask the DAG advisor for a ready-work choice at a public handoff."""
from __future__ import annotations

import hashlib
import json
import time
import uuid

from ..records import now, write_json
from . import work_revisits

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
PREREQUISITE_GUIDANCE = (
    " The actor has edited its selected work and removed a prerequisite that remains unfinished. "
    "Compare the old and revised work with the user's ordering requirements. Decide whether the "
    "first physical action can proceed, can help verify the prerequisite, or needs other work first. "
    "Give the specific evidence and consider other ready work while verification is pending."
)
ACTOR_GUIDANCE = (
    "A scheduling handoff can return an advisor_dispatch_opinion. Read active in the "
    "accepted reply for the selected work. You may choose another ready node with "
    "update_plan before moving. You control every robot action."
)


def describe_tool(spec):
    if spec['name'] != 'update_plan':
        return spec
    original = 'No planner or robot call is made.'
    return {**spec, 'description': spec['description'].replace(original, ACTOR_GUIDANCE)}


def apply_opinion(planner, mode, update, opinion):
    """Publish a still-current opinion and optionally assign the first ready work."""
    plan = planner.plan or {}
    revision = (planner.observation or {}).get('revision')
    if (not opinion or opinion['plan_version'] != update['version']
            or plan.get('version') != update['version'] or opinion['revision'] != revision):
        return update
    reply = {**update, 'advisor_dispatch_opinion': opinion}
    if mode != 'start-select' or opinion['decision'] != 'select_ready':
        return reply
    selected = opinion['node']
    if not any(node['id'] == selected and not node['after'] for node in plan['nodes']):
        return reply
    selection = {'source': 'advisor', 'actor_proposed': update['active'], 'selected': selected,
                 'report_version': update['version']}
    plan = {**plan, 'version': plan['version'] + 1, 'next': [selected],
            'execution': {**plan['execution'], 'active': selected, 'selection_at_start': selection}}
    write_json(planner.output / 'plan.json', plan)
    planner.plan = plan
    pending_clock = getattr(planner, 'pending_start_clock', None)
    if pending_clock is not None:
        pending_clock.select(plan)
    planner.events.append({'kind': 'dispatch_selection', 'at': now(), 'revision': revision,
                           'plan_version': plan['version'], **selection})
    return {**reply, 'version': plan['version'], 'active': selected, 'next': plan['next'],
            'selection_at_start': selection,
            **work_revisits.context(plan, planner.elapsed_robot_seconds, revision,
                                    getattr(planner, 'revisit_command_clock', None), pending_clock)}


def released_prerequisites(previous_nodes, update, arguments):
    """Identify direct prerequisites left pending when an actor edits and selects their successor."""
    active = update.get('active')
    edits = (arguments.get('changes') or {}).get('upsert', [])
    if active not in update.get('ready', ()) or not any(node['id'] == active for node in edits):
        return None
    previous = next((node for node in previous_nodes if node['id'] == active), None)
    if previous is None or not previous['after']:
        return None
    pending = {node['id']: node for node in update['remaining']}
    partial = update.get('actor_reported_partial', {})
    released = [{'id': key, 'work': pending[key]['work'], **({'partial': partial[key]} if key in partial else {})}
                for key in previous['after'] if key in pending]
    if released:
        return {'previous_work': previous, 'selected_work': pending[active],
                'unfinished_predecessors': released, 'actor_progress': arguments['progress']}
    return None


def advise(planner, mode, update, arguments, previously_active, previous_nodes=()):
    """Use an accepted actor update. Return an opinion without changing work or moving."""
    if not update.get('ok') or not update.get('ready') or not planner.observation or not planner.images:
        return None
    ready = update['ready']
    released = None
    if mode in ('start', 'start-select'):
        completed = {entry['id'] for entry in arguments['completed']}
        estimates = update.get('advisor_revisit_estimates', [])
        if (not update.get('active') or len(ready) < 2
                or not any(r['start'] in completed and r['start_reported'] for r in estimates)):
            return None
    elif mode == 'pause':
        if update.get('active') is not None or previously_active is None:
            return None
    elif mode == 'prerequisite':
        released = released_prerequisites(previous_nodes, update, arguments)
        if not released:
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
    if released:
        packet['prerequisite_edit'] = released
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
               'instructions': GUIDANCE + {'pause': PAUSE_GUIDANCE, 'prerequisite': PREREQUISITE_GUIDANCE}.get(mode, ''),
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
