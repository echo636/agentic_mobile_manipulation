"""Optional, advisory RGB-based review for the original single-actor DAG route."""
from __future__ import annotations

from .action_outcome import accepted
from collections import deque
import fcntl
import hashlib
import json
import time
import uuid

from ..records import now, write_json


PLAN_GUIDANCE = """
When a process can continue unattended, distinguish the observed start from a later check and stop in the DAG. Give the actor a practical first check time as an estimate and a cue for adjusting it. Only the robot's elapsed clock measures action time; a gap between model messages does not. If the clock is unavailable, say what timing evidence is available. If other requested work can safely fit before that check, select a bounded part of it and retain the revisit as outstanding work. Respect any order the user specified. A command being processed or a switch being on does not establish the material's final state.
"""

OBSERVABLE_PROGRESS_GUIDANCE = """
When work involves several similar units or an irreversible change, plan how the actor will identify the next pending input in the image after each operation. If combining or transforming units would erase the evidence needed later, choose a feasible arrangement, order, or batch size that preserves it. Include the observable boundary for counting a unit as complete in the relevant work node. Balance this against extra handling and travel. Leave quantities and outcomes that cannot yet be observed uncertain.
"""

PROCESS_WINDOW_GUIDANCE = """
The wait duration in the action interface describes one robot command. Estimate the physical process duration separately from the user's instructions, observable device settings, or ordinary knowledge of the process and load. In the relevant work node, give both a first useful inspection and a plausible completion window, their units and the basis of the estimate. A control indicator can support a claim about power; distinguish the evidence needed for the material change. Keep the result uncertain at an early inconclusive check, and choose what independent work, further elapsed time, or closer observation would resolve it.
"""

TRANSFER_COST_GUIDANCE = """
When several items must change places, compare taking each item directly to a ready destination with staging or moving items together. Consider whether a different ordering makes a destination ready sooner. Estimate extra pickups, releases, equipment moves and return trips for each feasible option using the robot's capabilities and the observed layout. If a missing observation about distance, access or capacity would change the choice, say which one. Choose the ordering with lower expected work while preserving the requested placements and sequence. Give the decisive tradeoff briefly in the relevant work node.
"""


def optional_plan_guidance(config):
    options = (
        ('plan_observable_progress', OBSERVABLE_PROGRESS_GUIDANCE),
        ('plan_process_window', PROCESS_WINDOW_GUIDANCE),
        ('plan_transfer_cost', TRANSFER_COST_GUIDANCE),
    )
    return ''.join(guidance for flag, guidance in options if config.get(flag))


ACTOR_GUIDANCE = """
For unattended work, keep the start reading and next check with the pending node. Choose the next ready work that fits before that check. Use elapsed_robot_seconds when the robot supplies it. If the planner sends observation advice after a repeated access cycle, use the current view to decide whether to try its suggested observation. You retain control of the DAG and all robot actions.
"""

REVIEW_GUIDANCE = """Advise the actor on a repeated access cycle. Use the supplied camera images, its own commands and public receipts. Propose one feasible way to gain a genuinely different observation, name the visible cue, and explain how seeing or missing it changes the next decision. Respect the user's task and order. A prior plan or a grasp or release command is an actor belief; if the hand sensor is unavailable, hand occupancy is unmeasured. Do not assert that the hand is empty or holding an item from those commands. You cannot move the robot or edit its plan."""

FIELDS = ('observation_action', 'visible_cue', 'if_seen', 'if_unseen')
REVIEW_SCHEMA = {'type': 'object', 'additionalProperties': False,
                 'properties': {k: {'type': 'string'} for k in FIELDS}, 'required': list(FIELDS)}


def reviewed_command(tool, arguments, receipt):
    """Keep the result the actor saw alongside its command, including older RGB receipts."""
    entry = {'tool': tool, 'arguments': arguments}
    if receipt.get('outcome') is not None:
        entry['outcome'] = receipt['outcome']
    effect = receipt.get('effect') or {}
    details = {key: effect[key] for key in ('status', 'message') if effect.get(key)}
    if details:
        entry['effect'] = details
    error = receipt.get('error') or {}
    if error.get('code'):
        entry['error_code'] = error['code']
    return entry


class AccessReview:
    """Share a claim across native-client reconnects without holding a lock during inference."""

    def __init__(self, planner):
        self.planner = planner
        self.state = planner.output / 'access_review_state.json'

        self.selections = deque(maxlen=4)
        self.cycle_revisions = None

    def claim(self, name, arguments, body, before=None):
        if name not in ('act', 'look') or not accepted(body):
            return False
        revision = (body.get('observation') or {}).get('revision')
        previous = arguments.get('revision')
        if (type(previous) is not int or type(revision) is not int or revision != previous + 1
                or not body.get('evidence_id')):
            return False
        signal = (body.get('visual_evidence') or {}).get('repeated_access') or {}
        expected = list(range(revision - 4, revision))
        access = name == 'act' and arguments.get('primitive') in ('open', 'close')
        detected = signal.get('revisions')
        if access and before and before[0] and before[0].get('revision') == previous:
            from .action_evidence import access_sample, repeated_access, valid_point
            from .placement_photos import camera_frames
            target = arguments.get('target') or {}
            frame = next(((meta, photo) for meta, photo in camera_frames(*before).values()
                          if meta['image_ref'] == target.get('image_ref')), None)
            if frame and valid_point(target.get('point')):
                meta, photo = frame
                self.selections.append(access_sample(arguments['primitive'], {**meta, 'data': photo.data},
                                                     target['point'], previous))
                if [s['revision'] for s in self.selections] == expected and repeated_access(self.selections):
                    detected = expected
        cycling = access and detected == expected
        self.cycle_revisions = expected if cycling else None
        with self.state.with_suffix('.lock').open('a') as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            state = json.loads(self.state.read_text()) if self.state.exists() else {}
            last = state.get('revision', -1)
            if revision <= last:
                return False
            new_cycle = cycling and (not state.get('cycling') or revision - 4 > last)
            write_json(self.state, {'revision': revision, 'cycling': cycling})
        return new_cycle

    def advise(self, body, *, evidence=None, earlier_images=(), guidance=REVIEW_GUIDANCE, event='access_review', schema=REVIEW_SCHEMA):
        planner = self.planner
        revision = body['observation']['revision']
        hand = (body.get('hand') or {}).get('state')
        context = {
            'task': planner.instruction,
            'capabilities': planner.capabilities,
            'actor_reported_plan': planner.plan,
            'hand_sensor_reading': hand if hand in ('empty', 'holding') else 'unavailable',
            'recent_public_commands': [
                reviewed_command(row['tool'], row['arguments'], row) for row in planner.feedback],
        }
        if evidence is None:
            evidence = {'cycle_source_revisions': self.cycle_revisions}
        context.update(evidence)
        if 'elapsed_robot_seconds' in body:
            context['elapsed_robot_seconds'] = body['elapsed_robot_seconds']
        content = [{'type': 'input_text', 'text': json.dumps(context, ensure_ascii=False)}, *earlier_images]
        for (_, label), image in zip(planner.labeled_frames, planner.images):
            content.extend([{'type': 'input_text', 'text': label},
                            {'type': 'input_image', 'image_url': f'data:{image.mimeType};base64,{image.data}',
                             'detail': 'original'}])
        content.extend(planner.selection_context)
        payload = {'model': planner.model, 'reasoning': {'effort': planner.effort}, 'store': False,
                   'instructions': guidance, 'input': [{'role': 'user', 'content': content}],
                   'text': {'format': {'type': 'json_schema', 'name': 'observation_advice',
                                       'strict': True, 'schema': schema}}}
        call_id = str(uuid.uuid4())
        ref = {'call_id': call_id, 'revision': revision, 'evidence_id': body['evidence_id']}
        planner.events.append({**ref, 'at': now(), 'kind': event + '_request', 'context': context,
                               'request_sha256': hashlib.sha256(json.dumps(payload).encode()).hexdigest()})
        started = time.monotonic()
        try:
            response = planner.request(payload)
            answer = json.loads(''.join(p.get('text', '') for m in response.get('output', [])
                if m.get('type') == 'message' for p in m.get('content', [])
                if p.get('type') == 'output_text'))
            if (not isinstance(answer, dict) or set(answer) != set(schema['required'])
                    or not all(isinstance(answer[k], str) and answer[k].strip() for k in schema['required']
                               if schema['properties'][k]['type'] == 'string')):
                raise ValueError('Invalid observation advice')
            if 'route_method' in answer and answer['route_method'] is not None:
                if not isinstance(answer['route_method'], str) or not answer['route_method'].strip():
                    raise ValueError('Invalid route method')
        except (ValueError, TypeError, KeyError, RuntimeError, OSError) as exc:
            planner.events.append({**ref, 'at': now(), 'kind': event + '_error',
                                   'latency_seconds': time.monotonic() - started,
                                   'error_type': type(exc).__name__})
            return None
        planner.events.append({**ref, 'at': now(), 'kind': event + '_response',
                               'latency_seconds': time.monotonic() - started, 'advice': answer,
                               'usage': response.get('usage'), 'client_call': response.get('client_call')})
        return {'revision': revision, **answer}
