"""Read-only second opinion on a proposed work completion in the original DAG."""
from __future__ import annotations

from .action_outcome import accepted
import fcntl
import hashlib
import json
import time
import uuid

from ..records import now, write_json


ACTOR_GUIDANCE = """
Before leaving work whose completion depends on an uncertain count, identity or relation, you can use review_work for an independent reading of your evidence. Give the DAG node, the current revision and what you think you observed. If the evidence is unresolved, choose a feasible view or keep the work outstanding. The review leaves your graph and robot untouched. Routine, directly observed changes can be reported in update_plan as usual.
"""

REVIEW_INSTRUCTION = (
    "Independently review one work-completion claim before the robot chooses its next work. "
    "Use the user's request, the work, the proposed evidence, the recent public commands and camera images. "
    "Say whether the observations support the entire claim, contradict it, or leave it unresolved. "
    "Give a concrete visible cue. If needed, name one observation the actor could obtain by inspecting a "
    "point in its RGB, recalling its own earlier image or moving to an accessible viewpoint. "
    "A command or a prior claim alone does not establish its effect. You cannot act or change the plan."
)

REVISIT_INSTRUCTION = (
    "Review the requested state change at this scheduled inspection. Compare the subject in the earlier "
    "robot photo before closing with the latest robot views after opening. Identify what is visible in "
    "both, which features were already present, and what changed. If you cannot establish the identity, "
    "quantity or requested change, report unresolved. Give one feasible next observation or action and "
    "the evidence the actor could obtain from it. Treat the plan and its time estimates as hypotheses. "
    "The actor controls the robot and decides whether to keep the work pending."
)

REVIEW_TOOL = {
    'name': 'review_work',
    'description': "Ask the existing planning advisor for an independent reading of a DAG work claim "
                   "using the current RGB and recent public actions. No graph edit or robot action.",
    'inputSchema': {'type': 'object', 'additionalProperties': False, 'properties': {
        'id': {'type': 'string', 'minLength': 1},
        'revision': {'type': 'integer', 'minimum': 0},
        'evidence': {'type': 'string', 'minLength': 1},
    }, 'required': ['id', 'revision', 'evidence']},
    'annotations': {'readOnlyHint': True, 'destructiveHint': False, 'openWorldHint': False},
}

DECISIONS = ('supported', 'contradicted', 'unresolved')
ANSWER = {'type': 'object', 'additionalProperties': False, 'properties': {
    'decision': {'type': 'string', 'enum': list(DECISIONS)},
    'cue': {'type': 'string'}, 'next_observation': {'type': 'string'},
}, 'required': ['decision', 'cue', 'next_observation']}


def review_work(planner, id, revision, evidence):
    return _review(planner, id, revision, evidence)


def review_reopened_work(planner, name, arguments, body):
    """Review a matched earlier photo when the actor inspects scheduled work."""
    if (name != 'act' or arguments.get('primitive') != 'open' or not accepted(body)
            or not body.get('reference_context') or not body.get('evidence_id')):
        return None
    observation = body.get('observation') or {}
    revision = observation.get('revision')
    reference = body.get('reference_image') or {}
    earlier = reference.get('revision')
    if (type(revision) is not int or type(arguments.get('revision')) is not int
            or arguments['revision'] + 1 != revision or type(earlier) is not int or not 0 <= earlier < revision):
        return None
    pictures = planner.labeled_frames
    if (len(pictures) != len(observation.get('images', [])) + 1
            or len(planner.images) != len(pictures) or pictures[-1][0] != reference.get('image')):
        return None
    plan = planner.plan or {}
    execution = plan.get('execution', {})
    active = execution.get('active')
    revisits = plan.get('revisits', [])
    revisit = next((row for row in revisits
                    if row['check'] == active and row['start'] in execution.get('completed', {})), None)
    comparison = {'before_close_revision': earlier, 'after_open_revision': revision}
    if revisit is None:
        # The actor can inspect before it reports the start complete. Associate the photo
        # pair with an intervening public request in that work, without inferring its effect.
        pending = []
        for row in revisits:
            request_revision = (row.get('handoff_request') or {}).get('revision')
            if row['start'] == active and type(request_revision) is int and earlier < request_revision < revision:
                pending.append(row)
        if len(pending) != 1:
            return None
        revisit, = pending
        comparison['unconfirmed_start_request_revision'] = revisit['handoff_request']['revision']
    comparison['planned_observation'] = revisit['inspection_evidence']
    result = _review(planner, revisit['check'], revision, 'The requested state change has occurred.', comparison)
    if result['ok']:
        return {**result, 'before_close_revision': earlier}
    return None


def _review(planner, id, revision, evidence, comparison=None, *, earlier_photo=None):
    observation = planner.observation
    if type(revision) is not int or not observation or revision != observation.get('revision') or not planner.images:
        return {'ok': False, 'error': 'A current RGB revision is required.'}
    if not isinstance(id, str) or not isinstance(evidence, str) or not evidence.strip():
        return {'ok': False, 'error': 'Provide a saved work id and the observation supporting the claim.'}
    plan = planner.plan or {}
    node = next((item for item in plan.get('nodes', []) if item['id'] == id), None)
    if node is None:
        node = plan.get('execution', {}).get('completed', {}).get(id)
    if not isinstance(node, dict) or not isinstance(node.get('work'), str):
        return {'ok': False, 'error': 'Provide a saved work id and the observation supporting the claim.'}
    packet = {'request': planner.instruction, 'work': node['work'], 'claim': evidence.strip(),
              'observation': observation, 'recent_public_commands': [
                  {key: row[key] for key in ('tool', 'arguments', 'effect', 'ok') if key in row}
                  for row in planner.feedback]}
    if planner.elapsed_robot_seconds is not None:
        packet['elapsed_robot_seconds'] = planner.elapsed_robot_seconds
    if comparison:
        packet['comparison'] = comparison
    content = [{'type': 'input_text', 'text': json.dumps(packet, ensure_ascii=False)}]
    frames = zip(planner.labeled_frames, planner.images, strict=True)
    for index, ((_, label), frame) in enumerate(frames):
        if earlier_photo and index >= len(observation.get('images', ())):
            break
        content.extend([{'type': 'input_text', 'text': label}, {'type': 'input_image',
                        'image_url': f'data:{frame.mimeType};base64,{frame.data}', 'detail': 'original'}])
    if earlier_photo:
        content.extend([{'type': 'input_text', 'text': json.dumps(comparison['earlier_close_view'])},
                        {'type': 'input_image', 'detail': 'original',
                         'image_url': 'data:' + earlier_photo['image']['mime_type'] + ';base64,' + earlier_photo['data']}])
    else:
        content.extend(planner.selection_context)
    payload = {'model': planner.model, 'reasoning': {'effort': planner.effort}, 'store': False,
               'instructions': REVISIT_INSTRUCTION if comparison else REVIEW_INSTRUCTION,
               'input': [{'role': 'user', 'content': content}],
               'text': {'format': {'type': 'json_schema', 'name': 'work_evidence', 'strict': True, 'schema': ANSWER}}}
    digest = hashlib.sha256(json.dumps(payload, sort_keys=True).encode()).hexdigest()
    # Different MCP transports can resume the same episode. Serialize advisory requests here
    # so an identical packet and claim can reuse the paid answer after a reconnect.
    event = 'reopened_work_review' if comparison else 'work_review'
    cache = planner.output / f'last_{event}.json'
    with cache.with_suffix('.lock').open('a') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        previous = json.loads(cache.read_text()) if cache.is_file() else {}
        ref = {'node': id, 'revision': revision, 'request_sha256': digest}
        if comparison:
            ref['before_close_revision'] = comparison['before_close_revision']
        if previous.get('request_sha256') == digest:
            result = previous['result']
            planner.events.append({'at': now(), 'kind': event + '_reused', **ref})
            return {**result, 'node': id, 'reused': True}
        ref['call_id'] = str(uuid.uuid4())
        planner.events.append({'at': now(), 'kind': event + '_request', 'claim': packet['claim'], **ref})
        start = time.monotonic()
        try:
            response = planner.request(payload)
            answer = json.loads(''.join(part['text'] for item in response['output'] if item.get('type') == 'message'
                                        for part in item['content'] if part.get('type') == 'output_text'))
            if (not isinstance(answer, dict) or set(answer) != set(ANSWER['required']) or
                    answer['decision'] not in DECISIONS or not isinstance(answer['cue'], str) or
                    not answer['cue'].strip() or not isinstance(answer['next_observation'], str) or
                    (answer['decision'] != 'supported' and not answer['next_observation'].strip())):
                raise ValueError('Invalid advisory answer')
        except (ValueError, KeyError, TypeError, RuntimeError, OSError) as exc:
            planner.events.append({'at': now(), 'kind': event + '_error', 'error_type': type(exc).__name__,
                                   'latency_seconds': time.monotonic() - start, **ref})
            return {'ok': False, 'error': 'The advisor returned no usable observation review.'}
        result = {'ok': True, 'node': id, 'revision': revision, 'advisor_opinion': answer, 'reused': False}
        planner.events.append({'at': now(), 'kind': event + '_response', 'answer': answer,
                               'latency_seconds': time.monotonic() - start, 'usage': response.get('usage'), **ref})
        write_json(cache, {'request_sha256': digest, 'result': result})
        return result
