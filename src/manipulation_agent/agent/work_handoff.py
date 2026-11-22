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
