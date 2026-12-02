"""An optional visual planner. It advises; only the actor can execute actions."""
from __future__ import annotations

from collections import deque
from dataclasses import dataclass
from graphlib import TopologicalSorter
import hashlib
import json
import time
from pathlib import Path
import uuid

from . import advisor_segment, trip_handoff, work_revisits
from .dag_dependencies import carried_dependencies, remaining_dependencies
from ..observations.boundary import labeled_rgb_images
from ..records import JsonlAppend, now, write_json

ACTOR_INSTRUCTION = '''
After initialize, use plan_task for a remaining-work DAG, then update_plan to select the work you will execute. Follow the current DAG. You may edit its work or dependencies in update_plan and select the next node in that same call; explain the observation or efficiency reason in progress. Preserve all unfinished requirements when combining or replacing nodes. Change the plan before changing work, rather than silently departing from it. Carry out the selected work using current RGB and manipulation skills; ordinary local corrections belong to that work and need no graph edit. At a work boundary, report completed node ids with brief observed evidence and select the next ready node. These updates do not call the planner. Use plan_task again when a different method needs broader planning. Make the selected segment and completion evidence specific about required quantities and forms; report partial work as partial. Switch the selected node when the work changes. Update memory with concise observed locations, inspected storage and uncertainties when useful. Before finish, reconcile the remaining work; tool success alone does not complete a work node.
'''

PLANNER_INSTRUCTION = '''Plan efficient robot work from the user's task, RGB observations and public action feedback.
Return one DAG of remaining work with observable outcomes, and select the next coherent work segment. Cover the whole remaining task coarsely; detail only near-term work. Keep uncertain identities, locations and results uncertain. Discover missing facts when needed without making unrelated work wait.
Write each work entry as one short sentence naming the work and observable result, preserving required quantities and forms; leave atomic-tool procedures to the actor.
Compare feasible ways to achieve the same results, including changing work order, combining work, reusing tools or setup, carrying groups and doing useful work during timed processes. Account for extra handling and likely recovery, not just travel. Choose one practical arrangement; do not output candidate debates or invented numerical costs.
Edges are necessary prerequisites, not a preferred sequence. Do not make locally feasible work depend on locating or preparing unrelated supplies; group near-term work that shares tools or a location. Preserve unaffected unfinished work when revising and remove completed work. Use stable node ids. Keep a concise memory of useful discoveries across plans: last observed object locations, inspected storage and important completed changes. Preserve their uncertainty, update contradicted facts, and do not treat an object outside the current view as never located.
The previous plan includes the actor's local edits, selected work and completion evidence, not verified world truth. Preserve useful edits and their rationale; use RGB and feedback to reopen contradicted completed work under its existing id. Select a next segment the actor can carry out before reporting its results.
Return concise JSON: nodes[{id, work, after}], next (an ordered list of node ids for the next segment), memory (short factual notes). When nothing remains, nodes and next are empty. You advise; the actor selects pixels and executes. Do not claim success from a plan or an unverified actor belief.
'''

PLAN_SCHEMA = {
    'type': 'object', 'additionalProperties': False,
    'properties': {
        'nodes': {'type': 'array', 'items': {
            'type': 'object', 'additionalProperties': False,
            'properties': {'id': {'type': 'string'}, 'work': {'type': 'string'},
                           'after': {'type': 'array', 'items': {'type': 'string'}}},
            'required': ['id', 'work', 'after']}},
        'next': {'type': 'array', 'items': {'type': 'string'}},
        'memory': {'type': 'array', 'items': {'type': 'string'}},
    },
    'required': ['nodes', 'next', 'memory'],
}

PLANNER_TOOL = {
    'name': 'plan_task',
    'description': 'Ask the visual planning subagent for an efficient remaining-work DAG and next segment. '
                   'Summarize progress, discoveries and uncertainties briefly. Current RGB and recent '
                   'public action feedback are supplied automatically. This does not move the robot.',
    'inputSchema': {'type': 'object', 'properties': {'progress': {'type': 'string'}},
                    'required': ['progress'], 'additionalProperties': False},
    'annotations': {'readOnlyHint': True, 'destructiveHint': False, 'openWorldHint': True},
}


UPDATE_PLAN_TOOL = {
    'name': 'update_plan',
    'description': 'Report completed work with observed evidence, optionally edit the remaining DAG, '
                   'and select the next ready node in one update. changes.upsert adds or replaces nodes; '
                   'changes.remove removes replaced nodes without marking them complete. Explain edits '
                   'in progress and preserve unfinished requirements. If a dependency is unnecessary, '
                   'edit it here before selecting that work. Optional memory replaces the saved factual '
                   'notes; omit it to keep them. No planner or robot call is made.',
    'inputSchema': {'type': 'object', 'additionalProperties': False, 'properties': {
        'completed': {'type': 'array', 'items': {'type': 'object', 'additionalProperties': False,
            'properties': {'id': {'type': 'string'}, 'evidence': {'type': 'string', 'minLength': 1}},
            'required': ['id', 'evidence']}},
        'active': {'type': ['string', 'null'], 'description': 'Ready node in the updated graph to execute, or null when pausing or finished.'},
        'progress': {'type': 'string', 'description': 'Short progress report; explain changed order or blocked work.'},
        'memory': {'type': 'array', 'items': {'type': 'string'},
                   'description': 'Concise observed locations, inspected areas and uncertainties. Replaces saved notes when supplied.'},
        'changes': {'type': ['object', 'null'], 'additionalProperties': False, 'properties': {
            'upsert': PLAN_SCHEMA['properties']['nodes'],
            'remove': {'type': 'array', 'items': {'type': 'string'}},
        }, 'required': ['upsert', 'remove']},
    }, 'required': ['completed', 'active', 'progress']},
    'annotations': {'readOnlyHint': True, 'destructiveHint': False, 'openWorldHint': False},
}


READ_PLAN_TOOL = {
    'name': 'read_plan',
    'description': 'Read your saved remaining-work DAG, selected work and completion evidence. Does not change the plan or move the robot.',
    'inputSchema': {'type': 'object', 'properties': {}, 'additionalProperties': False},
    'annotations': {'readOnlyHint': True, 'destructiveHint': False, 'openWorldHint': False},
}


def node_map(items):
    nodes = {node['id']: node for node in items}
    if len(nodes) != len(items) or any(
            dependency not in nodes for node in nodes.values() for dependency in node['after']):
        raise ValueError('Plan has duplicate or missing node ids')
    tuple(TopologicalSorter({key: node['after'] for key, node in nodes.items()}).static_order())
    return nodes


def parse_plan(response):
    text = ''.join(part.get('text', '') for item in response.get('output', [])
                   if item.get('type') == 'message' for part in item.get('content', [])
                   if part.get('type') == 'output_text')
    plan = json.loads(text)
    nodes = node_map(plan['nodes'])
    completed = set()
    for key in plan['next']:
        if key not in nodes or key in completed or not set(nodes[key]['after']) <= completed:
            raise ValueError('Next segment does not respect its prerequisites')
        completed.add(key)
    if nodes and not completed:
        raise ValueError('Remaining work has no next segment')
    return plan


@dataclass(frozen=True)
class Consultation:
    call_id: str
    payload: dict
    source_plan: dict | None
    revision: int
    feedback_count: int
    action_seconds: float
    started: float


class PlanningSubagent:
    def __init__(self, *, instruction, model, effort, request, output, capabilities, actor_authored=False):
        self.actor_authored = actor_authored
        self.instruction, self.model, self.effort = instruction, model, effort
        self.request, self.capabilities = request, capabilities
        self.output = Path(output)
        self.output.mkdir(parents=True, exist_ok=True)
        self.events = JsonlAppend(self.output / 'events.jsonl')
        plan_path = self.output / 'plan.json'
        self.plan = json.loads(plan_path.read_text()) if plan_path.exists() else None
        self.selection_context = []
        self.observation = None
        self.hand = None
        self.images = []
        self.labeled_frames = []
        self.feedback = deque(maxlen=8)
        self.feedback_count = 0
        self.action_seconds = 0.
        self.elapsed_robot_seconds = None
        self.plan_guidance = ''
        self.continue_ready_work = False
        self.plan_trip_handoffs = False
        self.work_checkpoints = False
        self.work_boundary_handoff = False
        self.active_work_reminder = False
        self.retain_work_dependencies = False
        self.work_revisits = False
        self.request_handoff = False
        self.select_request_handoff = False
        self.advisor_continuation = False
        self.revisit_close_photo = None
        self.show_launch_options = False
        self.prioritize_launch = False
        self.select_launch = False
        self.return_inspection = None
        self.work_place_recall = None
        self.start_work_clock = False
        self.revisit_command_clock = None
        self.track_control_requests = False
        self.pending_start_clock = None
        self.review_edited_work = False
        self.control_placement_memory = None
        self.work_target_history = None

    def observe(self, name, arguments, result):
        """Receive only the same MCP reply as the actor, including actual pixels."""
        body = next((json.loads(part.text) for part in result.content
                     if part.type == 'text' and part.text.startswith('{')), {})
        previous_revision = (self.observation or {}).get('revision')
        previous_clock = self.elapsed_robot_seconds
        remember_close = self.revisit_close_photo and name == 'act' and arguments.get('primitive') == 'close'
        keep_before = self.work_place_recall or self.control_placement_memory is not None or remember_close or self.work_target_history is not None
        before = (self.observation, self.images) if keep_before and self.observation else None
        if 'hand' in body:
            self.hand = body['hand']
        error = body.get('error')
        unavailable = isinstance(error, dict) and error.get('code') in {
            'episode_cancelled', 'episode_timeout', 'episode_closed', 'observation_unavailable'}
        observation = body.get('observation')
        if body.get('closed') or unavailable:
            self.observation, self.images, self.selection_context = None, [], []
            self.hand = None
            self.labeled_frames = []
            observation = None
        if observation and observation.get('observation_mode') == 'rgb_only':
            self.elapsed_robot_seconds = body.get('elapsed_robot_seconds')
            from ..evidence_server import planner_parts
            result, self.selection_context = planner_parts(result)
            images = [part for part in result.content if part.type == 'image']
            frames = list(labeled_rgb_images(observation, body.get('reference_image')))
            if len(images) != len(frames) or not images:
                raise ValueError('RGB metadata arrived without matching image content')
            self.observation, self.images, self.labeled_frames = observation, images, frames
        if self.track_control_requests and self.plan is not None:
            from . import control_requests
            row = control_requests.receipt(name, arguments, body, previous_revision, previous_clock,
                                           self.plan.get('execution', {}).get('active'))
            if row:
                pending = self.plan.get(control_requests.FIELD, [])
                if not any(r['receipt_revision'] == row['receipt_revision'] for r in pending):
                    updated = {**self.plan, control_requests.FIELD: [*pending, row]}
                    write_json(self.output / 'plan.json', updated)
                    self.plan = updated
                    self.events.append({'at': now(), 'kind': 'control_request_recorded', **row})
        if self.work_target_history is not None and name == 'act':
            self.work_target_history.observe(self, arguments, body, before)
        if remember_close:
            from . import revisit_photos
            revisit_photos.remember_close(self, arguments, body, before)
        if self.control_placement_memory is not None:
            self.control_placement_memory.observe(self, name, arguments, body, before)
        if self.pending_start_clock is not None:
            self.pending_start_clock.observe(self.plan, name, arguments, body, previous_revision, previous_clock)
        if self.revisit_command_clock is not None:
            self.revisit_command_clock.observe(name, arguments, body, previous_revision, previous_clock)
        if self.work_place_recall and name == 'act' and before:
            from .work_place_recall import capture
            capture(self, arguments, result, before)
        if name in {'act', 'look'}:
            active = (self.plan or {}).get('execution', {}).get('active')
            self.feedback.append({'tool': name, 'arguments': arguments,
                'actor_selected_work': active,
                **{key: body[key] for key in ('ok', 'evidence_id', 'effect', 'error', 'runtime', 'hand') if key in body}})
            self.feedback_count += 1
            self.action_seconds += body.get('runtime', {}).get('tool_seconds', 0.)
            clock_evidence = {}
            if self.start_work_clock:
                from .start_work_clock import clock_field
                clock_evidence = clock_field(self, name, arguments, body, active)
            self.events.append({'at': now(), 'kind': 'work_action', 'actor_selected_work': active, **clock_evidence,
                'plan_version': (self.plan or {}).get('version'),
                **({'selection_at_start': self.plan['execution']['selection_at_start']}
                   if (self.plan or {}).get('execution', {}).get('selection_at_start') else {}),
                'tool': name, 'arguments': arguments, 'ok': body.get('ok'), 'error': body.get('error'),
                'revision': (self.observation or {}).get('revision')})

        if self.request_handoff and self.plan is not None:
            updated = work_revisits.record_handoff(self.plan, name, arguments, body)
            if updated is not None:
                if self.select_request_handoff:
                    updated = work_revisits.select_requested_work(self.plan, updated)
                changed_work = self.plan['execution']['active'] != updated['execution']['active']
                write_json(self.output / 'plan.json', updated)
                self.plan = updated
                if changed_work:
                    if self.pending_start_clock is not None:
                        self.pending_start_clock.select(updated)
                    self.events.append({'at': now(), 'kind': 'advisor_request_handoff',
                                        'plan_version': updated['version'], **updated['execution']['request_selection']})

    def update(self, completed, active, progress, changes=None, memory=None, partial=None, *, inline_motor=False, control_observations=None):
        if control_observations is not None and not self.track_control_requests:
            return {'ok': False, 'error': 'Control request tracking is disabled.'}
        if partial is not None and not self.work_checkpoints:
            return {'ok': False, 'error': 'Partial work was not enabled for this episode.'}
        if self.plan is None and not self.actor_authored:
            return {'ok': False, 'error': 'Call plan_task to obtain a work graph first.'}
        current = self.plan or {'nodes': [], 'next': [], 'memory': [], 'version': 0}
        nodes = {node['id']: node for node in current['nodes']}
        changes = changes or {'upsert': [], 'remove': []}
        edited = {node['id']: node for node in changes['upsert']}
        if (len(edited) != len(changes['upsert']) or set(edited) & set(changes['remove'])
                or any(key not in nodes for key in changes['remove'])):
            return {'ok': False, 'error': 'Use unique edited ids and remove only remaining nodes.'}
        for key in changes['remove']:
            del nodes[key]
        nodes.update(edited)
        done = {item['id']: item['evidence'].strip() for item in completed}
        if any(key not in nodes or not evidence for key, evidence in done.items()):
            return {'ok': False, 'error': 'Report remaining node ids with observed completion evidence.'}
        previous = current.get('execution', {})
        completed_before = {key: value for key, value in previous.get('completed', {}).items()
                            if key not in edited}
        done_ids = set(completed_before) | set(done)
        if self.retain_work_dependencies:
            remaining, saved_edges = remaining_dependencies(
                nodes, previous.get('satisfied_dependencies', {}), edited, done_ids)
        else:
            remaining = [{**node, 'after': [key for key in node['after'] if key not in done_ids]}
                         for node in nodes.values() if node['id'] not in done]
        try:
            node_map(remaining)
        except ValueError as exc:
            return {'ok': False, 'error': str(exc)}
        ready = {node['id'] for node in remaining if not node['after']}
        if active is not None and active not in ready:
            if self.retain_work_dependencies:
                unmet = next((node['after'] for node in remaining if node['id'] == active), [])
                return {'ok': False, 'error': 'No changes saved. Resubmit your edits with a ready node, '
                        'or explicitly revise the prerequisites for independent work.',
                        'unmet_prerequisites': unmet, 'ready': sorted(ready)}
            return {'ok': False, 'error': 'Select ready work, or edit its unnecessary dependencies '
                    'with changes.upsert in this same update.', 'ready': sorted(ready)}
        revision = (self.observation or {}).get('revision')
        evidence = {**completed_before, **{key: {
            'work': nodes[key]['work'], 'evidence': value, 'revision': revision}
            for key, value in done.items()}}
        plan = {**current, 'version': current.get('version', 0) + 1, 'nodes': remaining,
            'memory': current['memory'] if memory is None else memory,
            'next': [active] if active else [],
            'execution': {'active': active,
                          'completed': evidence, 'progress': progress,
                          'basis': 'actor_reported_not_independently_verified'}}
        if self.retain_work_dependencies:
            plan['execution']['satisfied_dependencies'] = saved_edges
        if self.advisor_continuation:
            advisor_segment.revise(plan, current, edited, changes['remove'])
        if self.work_checkpoints:
            from .work_checkpoints import pending_notes
            try:
                notes = pending_notes(previous.get('partial', {}), partial or [], remaining, revision)
            except ValueError as exc:
                return {'ok': False, 'error': str(exc)}
            plan['execution']['partial'] = notes
        if self.track_control_requests:
            from . import control_requests
            plan.update(control_requests.reconcile(current, control_observations, self.observation))
        # A documented pause can hand off independent work while retaining its unfinished observation.
        boundary_choice = None
        prior = previous.get('active')
        parked = prior in done or any(row['id'] == prior for row in partial or ())
        if self.continue_ready_work and active is None and prior and parked:
            boundary_choice = advisor_segment.choose_ready_work(plan, prior)
            if boundary_choice:
                active = boundary_choice['id']
                plan['execution'].update(active=active, selection_source='ready_work_handoff')
                plan['next'] = [active]
        revisit_context = {}
        inspection_handoff = {}
        if self.work_revisits:
            changed_ids = set(edited) | set(changes['remove'])
            work_revisits.advance(plan, done, changed_ids, self.elapsed_robot_seconds, revision)
            if self.return_inspection:
                inspection_handoff = work_revisits.return_after_work(
                    current, plan, done, changed_ids, ready, self.return_inspection, inline_motor=inline_motor)
                active = plan['execution']['active']
            if self.start_work_clock:
                from .start_work_clock import bind_reports
                bind_reports(self, plan, done)
            if self.pending_start_clock is not None:
                self.pending_start_clock.select(plan)
            revisit_context = work_revisits.context(plan, self.elapsed_robot_seconds, revision,
                                                   self.revisit_command_clock, self.pending_start_clock)
        if self.review_edited_work:
            from .edited_work import retain_edits
            retain_edits(current, plan, changes['upsert'])
        if self.plan_trip_handoffs:
            trip_handoff.retain(plan)
        if self.work_place_recall and done:
            from .work_place_recall import bind_completion
            bind_completion(self, done, edited, evidence)
        write_json(self.output / 'plan.json', plan)
        self.plan = plan
        assigned = ({'ready_work_handoff': boundary_choice} if boundary_choice and
                    plan['execution'].get('selection_source') == 'ready_work_handoff' else {})
        self.events.append({'at': now(), 'kind': 'plan_execution_update', 'revision': revision,
            'plan_version': plan['version'], 'changes': changes,
            'previous_active': previous.get('active'), 'active': active,
            'completed': completed, 'progress': progress, 'memory': plan['memory'],
            **assigned, **inspection_handoff, **({'partial': partial} if partial else {}),
            **({'actor_control_observations': control_observations} if control_observations else {})})
        return {'ok': True, 'version': plan['version'], 'active': active,
                'remaining': remaining, 'next': plan['next'], 'ready': sorted(ready),
                'all_work_reported_complete': not remaining, **assigned, **revisit_context, **inspection_handoff,
                **(trip_handoff.selected(plan) if self.plan_trip_handoffs and
                   (active != previous.get('active') or active in edited) else {}),
                **(advisor_segment.context(plan, request_handoff=self.request_handoff) if self.advisor_continuation else {}),
                **(work_revisits.handoff_context(plan, self.elapsed_robot_seconds, revision) if self.request_handoff else {}),
                **(control_requests.context(plan) if self.track_control_requests else {}),
                **({'satisfied_dependencies': saved_edges} if self.retain_work_dependencies and saved_edges else {}),
                **({'actor_reported_partial': notes} if self.work_checkpoints and notes else {})}

    def action_context(self):
        """A short reminder of declared intent, not an action-to-node verifier."""
        if self.plan is None:
            return None
        active = self.plan.get('execution', {}).get('active')
        context = {'actor_selected_work': active, 'plan_version': self.plan.get('version')}
        if self.advisor_continuation:
            context.update(advisor_segment.context(self.plan, request_handoff=self.request_handoff))
        if selection := self.plan.get('execution', {}).get('request_selection'):
            context.update(selection_source='advisor_request_handoff', request_selection=selection)
            if self.plan_trip_handoffs and selection.get('receipt_revision') == (self.observation or {}).get('revision'):
                context.update(trip_handoff.selected(self.plan))
        if self.plan.get('execution', {}).get('selection_source') == 'deferred_inspection':
            context['selection_source'] = 'deferred_inspection'
        if selection := self.plan.get('execution', {}).get('selection_at_start'):
            context['selection_at_start'] = selection
        if self.work_revisits:
            context.update(work_revisits.context(self.plan, self.elapsed_robot_seconds,
                                                 (self.observation or {}).get('revision'), self.revisit_command_clock,
                                                 self.pending_start_clock))
        if self.request_handoff:
            context.update(work_revisits.handoff_context(self.plan, self.elapsed_robot_seconds,
                                                         (self.observation or {}).get('revision')))
        if active is not None:
            node = next((n for n in self.plan['nodes'] if n['id'] == active), None)
            if node and (self.active_work_reminder or node.get('route_method')):
                context['selected_work_description'] = node['work']
                if method := node.get('route_method'):
                    context['selected_work_description'] = method
                    context['work_objective'] = node['work']
        if self.work_checkpoints:
            note = self.plan.get('execution', {}).get('partial', {}).get(active)
            if note:
                context['actor_reported_partial'] = note
                if any(offer['start'] == active and 'inspect_on_return' in offer
                       for offer in context.get('request_handoff', ())):
                    context.pop('selected_work_description', None)
        if self.track_control_requests:
            from . import control_requests
            context.update(control_requests.context(self.plan))
        if active is None and self.plan['nodes']:
            context['select_work_with'] = 'update_plan'
        return context

    def selected_work_ready(self):
        active = (self.plan or {}).get('execution', {}).get('active')
        return any(node['id'] == active and not node['after']
                   for node in (self.plan or {}).get('nodes', []))

    def prepare_consultation(self, progress):
        if self.actor_authored:
            return {'ok': False, 'error': 'Author and revise your DAG through update_plan.'}
        if self.observation is None:
            return {'ok': False, 'error': 'Initialize to obtain current RGB before consulting the planner.'}
        context = {'task': self.instruction, 'progress_from_actor': progress,
            'previous_plan': self.plan, 'observation': self.observation, 'hand': self.hand,
            'recent_action_feedback': list(self.feedback),
            'earlier_feedback_omitted': self.feedback_count - len(self.feedback),
            'actions_since_plan': self.feedback_count, 'action_seconds_since_plan': self.action_seconds}
        if self.track_control_requests and self.plan is not None:
            from . import control_requests
            context['previous_plan'] = {k: v for k, v in self.plan.items() if k not in control_requests.MEMORY_FIELDS}
            context.update(control_requests.context(self.plan))
        if self.elapsed_robot_seconds is not None:
            context['elapsed_robot_seconds'] = self.elapsed_robot_seconds
        if not any('tool_seconds' in r.get('runtime', {}) for r in self.feedback):
            context.pop('action_seconds_since_plan')
        earlier_images = []
        if self.work_target_history is not None:
            earlier, earlier_images = self.work_target_history.for_consultation(self)
            if earlier:
                context['earlier_work_target'] = earlier
        content = [{'type': 'input_text', 'text': json.dumps(context, ensure_ascii=False)}]
        for (_, label), part in zip(self.labeled_frames, self.images):
            content += [{'type': 'input_text', 'text': label},
                        {'type': 'input_image', 'image_url': f'data:{part.mimeType};base64,{part.data}',
                         'detail': 'original'}]
        content.extend(self.selection_context)
        content.extend(earlier_images)
        payload = {'model': self.model, 'instructions': PLANNER_INSTRUCTION + self.plan_guidance + '\n\nRobot capabilities:\n' + self.capabilities,
                   'reasoning': {'effort': self.effort}, 'store': False,
                   'input': [{'role': 'user', 'content': content}],
                   'text': {'format': {'type': 'json_schema', 'name': 'remaining_work',
                                       'strict': True, 'schema': work_revisits.plan_schema(PLAN_SCHEMA, request_handoff=self.request_handoff) if self.work_revisits else PLAN_SCHEMA}}}
        call_id = str(uuid.uuid4())
        started = time.monotonic()
        if self.plan_trip_handoffs:
            response_format = payload['text']['format']
            response_format['schema'] = trip_handoff.schema(response_format['schema'])
        self.events.append({'at': now(), 'kind': 'planner_request', 'call_id': call_id,
            'model': self.model, 'effort': self.effort, 'context': context,
            'instructions': payload['instructions'], 'image_count': sum(part['type'] == 'input_image' for part in content),
            'image_refs': [frame for frame, _ in self.labeled_frames],
            'request_sha256': hashlib.sha256(json.dumps(payload).encode()).hexdigest()})
        return Consultation(call_id, payload, self.plan, self.observation.get('revision'),
                            self.feedback_count, self.action_seconds, started)

    def consult(self, progress):
        ticket = self.prepare_consultation(progress)
        if isinstance(ticket, dict):
            return ticket
        try:
            response = self.request(ticket.payload)
        except (ValueError, KeyError, TypeError, RuntimeError, OSError) as exc:
            return self.consultation_error(ticket, exc)
        return self.install_consultation(ticket, response, time.monotonic() - ticket.started)

    def consultation_error(self, ticket, exc):
        error = {'ok': False, 'error': 'Planner did not return a usable plan; keep the previous selected work if any, or retry plan_task.',
                 'error_type': type(exc).__name__}
        self.events.append({'at': now(), 'kind': 'planner_error', 'call_id': ticket.call_id, **error})
        return error

    def install_consultation(self, ticket, response, latency):
        call_id = ticket.call_id
        first_plan = ticket.source_plan is None
        opening_options = {}
        try:
            # Retain only public output text and usage, never private reasoning.
            public = [item for item in response.get('output', []) if item.get('type') == 'message']
            self.events.append({'at': now(), 'kind': 'planner_response', 'call_id': call_id,
                'latency_seconds': latency, 'usage': response.get('usage'),
                'status': response.get('status'), 'client_call': response.get('client_call'), 'output': public})
            if self.plan is not ticket.source_plan:
                return {'ok': False, 'status': 'superseded',
                        'message': 'Your saved DAG changed during consultation. Continue with your current DAG.'}
            plan = parse_plan(response)
            if self.plan_trip_handoffs:
                trip_handoff.install(plan)
            if self.advisor_continuation:
                plan['advisor_segment'] = list(plan['next'])
            plan['version'] = (self.plan or {}).get('version', 0) + 1
            execution = (self.plan or {}).get('execution')
            if execution is not None:
                nodes = {node['id']: node for node in plan['nodes']}
                if self.work_checkpoints:
                    missing = execution.get('partial', {}).keys() - nodes.keys()
                    if missing:
                        # Keep the committed graph. Only the actor retires its own outstanding checks.
                        error = {'ok': False, 'error': 'Proposed DAG dropped unfinished partial work.',
                                 'remaining_partial_ids': sorted(missing), 'error_type': 'missing_partial_work'}
                        self.events.append({'at': now(), 'kind': 'planner_error', 'call_id': call_id, **error})
                        return error
                active = execution.get('active')
                if active not in nodes or nodes[active]['after']:
                    active = None
                plan['execution'] = {**execution, 'active': active,
                    'completed': {key: value for key, value in execution['completed'].items() if key not in nodes}}
                if active != execution.get('active'):
                    plan['execution'].pop('selection_at_start', None)
                    if plan['execution'].pop('request_selection', None):
                        plan['execution'].pop('selection_source', None)
                if self.retain_work_dependencies:
                    plan['execution']['satisfied_dependencies'] = carried_dependencies(
                        nodes, execution.get('satisfied_dependencies', {}), plan['execution']['completed'])
            if self.track_control_requests:
                from . import control_requests
                plan.update({key: (self.plan or {}).get(key, []) for key in control_requests.MEMORY_FIELDS})
            if self.work_revisits:
                work_revisits.install(plan, self.plan)
                if first_plan and self.show_launch_options:
                    plan, opening_options = work_revisits.initial_segment(
                        plan, prioritize_launch=self.prioritize_launch, select_launch=self.select_launch)
            write_json(self.output / 'plan.json', plan)
            self.plan = plan
            if self.pending_start_clock is not None:
                self.pending_start_clock.reset()
        except (ValueError, KeyError, TypeError, RuntimeError, OSError) as exc:
            return self.consultation_error(ticket, exc)
        # Keep every observation made while the advisor was working (within the normal history window).
        self.feedback_count -= ticket.feedback_count
        self.action_seconds -= ticket.action_seconds
        while len(self.feedback) > self.feedback_count:
            self.feedback.popleft()
        if self.track_control_requests:
            from . import control_requests
            return {'ok': True, **{k: v for k, v in self.plan.items() if k not in control_requests.MEMORY_FIELDS},
                    **control_requests.context(self.plan), **opening_options}
        return {'ok': True, **self.plan, **opening_options}
