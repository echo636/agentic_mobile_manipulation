"""Tool discovery for the strict RGB feedback proxy."""


from ..contracts import ACTOR_FINISH_CRITERIA, FINISH_ACK
from .navigation_help import NAVIGATION_CONTRACT, NAVIGATION_TARGET


def feedback_tool_description(tool, *, controller_feedback=False):
    """Describe the observations delivered by this proxy for the upstream motor."""
    description = tool.description or ''
    if tool.name == 'finish':
        return ACTOR_FINISH_CRITERIA + FINISH_ACK
    if tool.name != 'act':
        return description
    lines = description.split('\n')
    for index, line in enumerate(lines):
        if line.startswith(('Replies report hand.state ', 'Read hand.state when supplied.')):
            lines[index] = ('Gripper occupancy is available only when supplied by a gripper sensor. '
                            'Use the pickup image and current views when occupancy is unavailable.')
        else:
            if NAVIGATION_CONTRACT not in line:
                line = line.replace(NAVIGATION_TARGET, NAVIGATION_TARGET + ' ' + NAVIGATION_CONTRACT)
            line = line.replace('open/close require an empty hand.',
                                'open/close require an empty hand. Selecting a movable door or its handle '
                                'can open one panel. A close command can shut several panels together.')
            lines[index] = line.replace('Read transferred/remaining counts and source_has_more_material; '
                                        'one call may leave some contents behind.',
                                        'One call may leave contents behind. Inspect the source and destination '
                                        'in the RGB to determine what moved.')
    if controller_feedback:
        lines.append('Read outcome and effect.message for the action result. An unconfirmed result needs observation.')
    else:
        lines.append('The request_processed receipt acknowledges the command. Verify its physical effect in the returned images.')
    return '\n'.join(lines)


def with_action_intent(schema, *, continuation=False):
    """Expose the actor's intended physical result in its own tool-call history."""
    fields = {}
    if continuation:
        fields['next_if_observed'] = {
            'type': 'string',
            'description': ('Name the next concrete task action you intend to take if you see the intended '
                            'effect. Include the relevant target or landmark when visible. Revise it if the observation differs.'),
        }
    fields['intended_effect'] = {
        'type': 'string',
        'description': 'Briefly state the physical result this request is intended to produce for the current task.',
    }
    return {**schema, 'properties': {**fields, **schema['properties']},
            'required': [*fields, *schema['required']]}
