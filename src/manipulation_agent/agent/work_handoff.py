"""An actor may select its next DAG node with the first motor command for that node."""
from jsonschema import Draft202012Validator

from .planning_subagent import UPDATE_PLAN_TOOL
from .work_checkpoints import update_tool

_INLINE = """
When the current image already supports your first action on a ready node, you can select that node and issue the action in one act or look call. Set work_update to the last saved plan version, your completion evidence, the next active node, and your progress. Omit work_update while continuing the same node. """
ACTOR_INSTRUCTION = _INLINE + "Use update_plan for edits, partial work, or a handoff that needs more information before movement.\n"
CHECKPOINT_INSTRUCTION = _INLINE + (
    "If the work you are leaving is unfinished, save its observation and remaining check in work_update.partial "
    "while issuing the first action on the next ready node. Use update_plan for graph edits or a handoff "
    "that needs more information before movement.\n")

_update_fields = UPDATE_PLAN_TOOL['inputSchema']['properties']
HANDOFF_SCHEMA = {
    'type': ['object', 'null'],
    'description': 'Optionally select ready work before this one motor command. A rejected update sends no command.',
    'properties': {
        'version': {'type': 'integer', 'minimum': 1, 'description': 'The last plan version you observed.'},
        'completed': _update_fields['completed'],
        'active': {'type': 'string', 'minLength': 1, 'description': 'Ready work selected for this command.'},
        'progress': _update_fields['progress'],
    },
    'required': ['version', 'completed', 'active', 'progress'],
    'additionalProperties': False,
}
_partial = update_tool(UPDATE_PLAN_TOOL)['inputSchema']['properties']['partial']
CHECKPOINT_SCHEMA = {**HANDOFF_SCHEMA, 'properties': {**HANDOFF_SCHEMA['properties'], 'partial': _partial}}
_handoff_validators = {False: Draft202012Validator(HANDOFF_SCHEMA), True: Draft202012Validator(CHECKPOINT_SCHEMA)}


def motor_schema(schema, *, work_checkpoints=False):
    handoff = CHECKPOINT_SCHEMA if work_checkpoints else HANDOFF_SCHEMA
    return {**schema, 'properties': {**schema['properties'], 'work_update': handoff}}


def select_for_action(planner, arguments, handoff, motor_validator):
    version = (planner.plan or {}).get('version')
    revision = (planner.observation or {}).get('revision')
    validator = _handoff_validators[bool(planner.work_checkpoints)]
    if not isinstance(handoff, dict) or not validator.is_valid(handoff) or not motor_validator.is_valid(arguments):
        error = 'Use valid motor arguments and the documented work_update fields.'
    elif version != handoff['version'] or revision is None or revision != arguments.get('revision'):
        error = 'Refresh the current observation and plan version before submitting this handoff.'
    else:
        result = planner.update(handoff['completed'], handoff['active'], handoff['progress'],
                                partial=handoff.get('partial'), inline_motor=True)
        if result['ok']:
            return result
        return {'ok': False, 'motor_dispatched': False, 'plan_version': version, 'plan_feedback': result,
                'error': {'code': 'work_update_rejected', 'message': result['error']}}
    return {'ok': False, 'motor_dispatched': False, 'plan_version': version,
            'error': {'code': 'work_update_rejected', 'message': error}}


BOUNDARY_INSTRUCTION = """
At a work boundary, choose the next ready item in update_plan and record uncertain outcomes on their original node in partial. The progress field is optional. If initialize returns a saved_work_handoff, you are taking over the same running robot. Use the saved DAG, recent receipts and current camera views to choose and start feasible work. A whole-task obstacle can still be reported with finish.
"""


def boundary_tool(spec):
    schema = spec['inputSchema']
    fields = dict(schema['properties'])
    fields['active'] = {**fields['active'], 'description': 'Next ready node, or null to leave the selection to the next work turn.'}
    fields['progress'] = {**fields['progress'], 'description': 'Optional observation or reason for a graph edit.'}
    return {**spec, 'inputSchema': {**schema, 'properties': fields,
            'required': [k for k in schema['required'] if k != 'progress']}}


class WorkTurn:
    """Move control at an unassigned boundary. The scene and the saved plan belong to the episode."""

    def __init__(self, planner, *, handoff_partial_work=False):
        from pathlib import Path
        import json

        self.planner = planner
        self.handoff_partial_work = handoff_partial_work
        self.path = Path(planner.output) / 'work_turn.json'
        self.saved = json.loads(self.path.read_text()) if self.path.is_file() else {}
        self.transferred = False

    def transfer(self, result, previous_active, partial=()):
        from ..records import write_json

        revision = (self.planner.observation or {}).get('revision')
        if (not result.get('ok') or not previous_active or type(revision) is not int
                or self.saved.get('revision') == revision):
            return result
        selected = result.get('active')
        ready_handoff = result.get('ready_work_handoff')
        if getattr(self.planner, 'continue_ready_work', False):
            # Keep the acting thread when the actor has made a choice or only verification remains.
            if not ready_handoff or selected != ready_handoff['id']:
                return result
        elif selected is None:
            if not any(node != previous_active for node in result.get('ready', ())):
                return result
        elif (not self.handoff_partial_work or selected == previous_active
              or not any(note['id'] == previous_active for note in partial)):
            return result
        self.saved = {'revision': revision, 'version': result['version'],
                      'previous_active': previous_active, 'recent_actions': list(self.planner.feedback),
                      'feedback_count': self.planner.feedback_count, 'action_seconds': self.planner.action_seconds}
        if ready_handoff:
            self.saved['selected_ready_work'] = ready_handoff
        write_json(self.path, self.saved)
        self.transferred = True
        return {**result, 'work_boundary_transfer': True}

    def receive(self, body):
        plan = self.planner.plan or {}
        if (not self.saved or self.saved.get('version') != plan.get('version')
                or self.saved['revision'] != (body.get('observation') or {}).get('revision')):
            return None
        self.planner.feedback.clear()
        self.planner.feedback.extend(self.saved['recent_actions'])
        self.planner.feedback_count = self.saved['feedback_count']
        self.planner.action_seconds = self.saved['action_seconds']
        instruction = 'Choose and start a feasible ready item using this DAG and the current views.'
        if self.handoff_partial_work or self.saved.get('selected_ready_work'):
            active = plan.get('execution', {}).get('active')
            if active:
                work = next(node['work'] for node in plan['nodes'] if node['id'] == active)
                instruction = f'Your next work is already selected: {work} Use the current views to take its first action. Replan if observations change the method.'
            else:
                instruction = 'The saved DAG is current. Choose a feasible ready item and start it using the current views.'
        return {'saved_work_handoff': {'plan': plan, 'previous_active': self.saved['previous_active'],
                'recent_actions': self.saved['recent_actions'], 'instruction': instruction}}


def transferred_work_event(event):
    """Only a completed planner-issued transfer is an actor turn boundary."""
    import json
    if not isinstance(event, dict) or event.get('type') != 'item.completed':
        return False
    item = event.get('item') or {}
    if (item.get('type'), item.get('server'), item.get('tool')) != ('mcp_tool_call', 'manipulation', 'update_plan'):
        return False
    result = item.get('result') or {}
    if item.get('error') or result.get('isError'):
        return False
    for part in result.get('content') or ():
        if part.get('type') != 'text':
            continue
        try:
            body = json.loads(part['text'])
        except (KeyError, TypeError, ValueError):
            continue
        if isinstance(body, dict) and body.get('ok') is True and body.get('work_boundary_transfer') is True:
            return True
    return False
