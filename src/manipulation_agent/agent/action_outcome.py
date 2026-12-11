"""Public primitive outcomes from navigation, actuator commands and gripper measurements."""

from ..observations.boundary import ATTACHMENT_FAILURES, ATTACHMENT_SUCCESS, ERROR_MESSAGES, LOCAL_STANCE_MESSAGES, RELEASE_FAILURE_MESSAGES, SWITCH_SUCCESS

NAVIGATION = {
    'reached': ('success', 'Reached the selected destination.'),
    'approached': ('success', 'Reached a feasible position near the selected point.'),
    'incomplete': ('failed', 'Did not reach the selected destination.'),
    'already_at_closest_approach': ('failed', 'No closer approach was reached.'),
    'endpoint_applied': ('unconfirmed', 'Navigation command applied. Arrival is unconfirmed.'),
}
# Report only controller problems a robot can observe when selecting or moving.
COMMAND_PROBLEMS = {
    'hand_occupied': ERROR_MESSAGES['hand_occupied'],
    'empty_hand': ERROR_MESSAGES['empty_hand'],
    'execution_error': 'The executor failed during the action. Its physical effect is unknown.',
    'physics_instability': 'The simulator reported unstable physics during the action.',
    'action_timeout': 'The executor timed out during the action.',
    'sampling_error': 'The executor could not find a feasible pose for the action.',
    'placement_surface_unavailable': 'No receiving surface was found at the selected point.',
    'fixed_object': 'Cannot grasp the selected surface.',
    'container_closed': 'The controller requires an open container for this operation.',
    'same_placement_object': 'The selected point is not a separate placement destination. No release was executed.',
    'no_surface_at_point': 'No target surface was found at the selected pixel.',
    'invalid_visual_target': 'The controller cannot use the selected target for this action.',
    'needs_macro_navigation': 'The target is outside the local approach range.',
    'local_adjustment_blocked': 'The local approach was blocked.',
    'local_adjustment_exhausted': 'The local controller ran out of attempts.',
    'look_rotation_blocked': 'The requested turn was blocked.',
    'navigation_unreachable': 'The controller found no route to the selected target.',
    'navigation_search_exhausted': 'Route search ended before a route was found.',
    'navigation_invalid_start': 'The controller could not start from the current base position.',
    'navigation_stalled': 'The base made no navigation progress.',
    'navigation_path_blocked': 'The selected route was blocked.',
}
PLACEMENTS = {
    'place_on_top': 'on top of', 'place_inside': 'inside',
    'place_under': 'under', 'place_next_to': 'next to',
}



# These codes originate in simulator state checks. Describe only the rejected
# operation, even when the lower-level diagnostic knows the state of the world.
_REFUSAL_OVERRIDES = {
    'material_dispenser_off': 'The controller could not draw material from the selected source.',
    'material_source_empty': 'The controller could not draw material from the selected source.',
    'no_removable_material': 'The controller could not use this tool on the selected surface.',
    'post_condition_error': 'The controller rejected the command before execution.',
    'postcondition_error': 'The controller rejected the command before execution.',
    'execution_error': 'The controller reported an execution error before starting the command.',
}


def refusal_reason(primitive, error):
    """Render a pre-dispatch error from known codes and stages, never raw exception text."""
    code = error.get('code')
    stage = error.get('stage')
    if code == 'pre_condition_error' and stage == 'unsupported_object_action':
        return 'The selected object does not support the requested action.'
    if code in {'local_adjustment_blocked', 'local_adjustment_exhausted'} and stage in LOCAL_STANCE_MESSAGES:
        return LOCAL_STANCE_MESSAGES[stage]
    if code == 'unsupported_relation' and primitive in {'attach', 'hang'}:
        return 'The controller rejected this attachment as incompatible with the selection.'
    if code == 'unsupported_relation' and primitive == 'place_inside':
        return 'The controller cannot place the held item inside the selected target.'
    return (_REFUSAL_OVERRIDES.get(code) or COMMAND_PROBLEMS.get(code) or ERROR_MESSAGES.get(code)
            or 'The controller did not execute the command. No specific public reason is available.')


def accepted(body):
    """An unconfirmed physical effect can still be a valid, issued request."""
    return body.get('ok') is True or body.get('outcome') == 'unconfirmed'


def receipt_outcome(name, body):
    """Use the public verdict. Older recordings only have ok and a controller status."""
    if body.get('outcome') is not None:
        return body['outcome']
    ok = body.get('ok', True if name == 'initialize' else None)
    if ok is False:
        return 'failed'
    if ok is not True:
        return 'unconfirmed'
    effect = body.get('effect') or {}
    status = effect.get('navigation_status') or effect.get('status')
    if status in NAVIGATION:
        return NAVIGATION[status][0]
    if status == 'completed' or (status is None and name in ('initialize', 'look')):
        return 'success'
    return 'unconfirmed'


def recorded_request(effect):
    # Remember the actor's request even when its motor supplied no dispatch
    # telemetry. The DAG must not infer that the physical effect occurred.
    return effect.get('status') in {'request_processed', 'unknown', 'started', 'release_executed',
                                    'completed', 'command_completed', 'approached', 'reached', 'endpoint_applied'}


def classify(primitive, raw, hand, previous_hand):
    motor = raw.get('effect') or {}
    error = raw.get('error') or {}
    command = raw.get('manipulation_command') or {}
    dispatched = (command.get('dispatched') if command.get('source') == 'manipulation_controller'
                  else None)
    motor_completed = (raw.get('ok') is True and motor.get('primitive') == primitive
                      and motor.get('status') == 'completed')
    completed = motor_completed and motor.get('verification') == 'executor_operation_only'

    if primitive in PLACEMENTS and raw.get('ok') is False:
        if error.get('code') == 'postcondition_error' and error.get('stage') in RELEASE_FAILURE_MESSAGES:
            return 'failed', 'failed_after_release', RELEASE_FAILURE_MESSAGES[error['stage']]
        if error.get('stage') == 'released_rolled_back':
            return 'failed', 'not_placed', 'Placement failed. The original grasp was restored.'
        if error.get('stage') == 'rollback_unconfirmed':
            return 'failed', 'incomplete', 'Placement failed. The gripper state could not be confirmed.'
    # Some motors omit dispatch telemetry even on an explicit precondition refusal.
    code = error.get('code')
    selection_refused = (code == 'pre_condition_error' and error.get('stage') == 'unsupported_object_action')
    precondition_refused = (code in {'empty_hand', 'hand_occupied', 'container_closed', 'unsupported_relation'}
                            and error.get('world_may_have_changed') is False)
    if dispatched is False or (dispatched is None and raw.get('ok') is False
                               and (selection_refused or precondition_refused)):
        return 'failed', 'not_executed', refusal_reason(primitive, error)
    if primitive == 'grasp' and raw.get('ok') is False and code == 'grasp_load_limit':
        return 'failed', 'not_executed', ERROR_MESSAGES[code]
    problem = COMMAND_PROBLEMS.get(code)
    if primitive in SWITCH_SUCCESS:
        if motor_completed and motor.get('verification') == 'switch_state_after_step':
            return 'success', 'completed', SWITCH_SUCCESS[primitive]
        if completed:
            return 'success', 'completed', ('Switch-on succeeded.' if primitive == 'toggle_on' else 'Switch-off succeeded.')
        if raw.get('ok') is False:
            if code == 'postcondition_error':
                return 'failed', 'incomplete', 'The switch failed its post-action check.'
            return 'failed', 'incomplete', problem or ERROR_MESSAGES.get(code) or 'Switch operation failed.'
    if primitive in {'attach', 'hang'}:
        if (raw.get('ok') is True and motor.get('primitive') == primitive
                and motor.get('status') == 'completed' and motor.get('verification') == 'attachment_after_settling'):
            return 'success', 'completed', ATTACHMENT_SUCCESS
        failure = ATTACHMENT_FAILURES.get((code, error.get('stage')))
        if raw.get('ok') is False and failure:
            return 'failed', 'not_attached', failure
    if primitive == 'wipe':
        if raw.get('ok') is True and motor.get('primitive') == 'wipe' and motor.get('wipe_command') == 'executed':
            return 'success', 'completed', 'The controller executed the wipe command.'
        if raw.get('ok') is False:
            return 'failed', 'not_completed', problem or 'The controller did not complete the wipe command.'
    if raw.get('ok') is False and problem is not None:
        return 'failed', 'incomplete', problem
    if primitive == 'navigate_to':
        if motor.get('primitive') == primitive and raw.get('ok') is True:
            status = motor.get('navigation_status')
            if status in NAVIGATION:
                outcome, message = NAVIGATION[status]
                return outcome, status, message
            return 'unconfirmed', 'unknown', 'Arrival is unconfirmed.'
        if raw.get('ok') is False:
            return 'failed', 'incomplete', 'The navigation command did not complete.'
    if primitive in {'look', 'wait'}:
        if completed:
            return 'success', 'completed', 'Turn completed.' if primitive == 'look' else 'Wait completed.'
        if raw.get('ok') is False:
            return 'failed', 'incomplete', 'The requested motion or wait did not complete.'
    if primitive == 'open' and completed:
        opening = motor.get('opening')
        if isinstance(opening, dict) and opening.get('other_panels_not_operated') is True:
            return 'unconfirmed', 'command_completed', 'Opening command completed on only the selected part of the object.'
        return 'unconfirmed', 'command_completed', 'Opening command completed. Check the returned views for access.'
    if primitive == 'close' and completed:
        return 'unconfirmed', 'command_completed', 'Closing command completed. This command can shut several panels of the selected object together.'
    if completed and primitive == 'attach':
        return 'unconfirmed', 'command_completed', 'Attachment command completed.'
    if primitive == 'grasp' and raw.get('ok') is False:
        return 'failed', 'incomplete', 'The grasp controller reported failure.'
    if primitive == 'grasp' and (dispatched is True or completed):
        if hand == 'empty':
            return 'failed', 'incomplete', 'The gripper is empty after the grasp.'
        if hand == 'holding' and previous_hand == 'empty':
            return 'success', 'completed', 'The gripper now holds an object.'
        if completed:
            return 'success', 'completed', 'Grasp succeeded on the selected object.'
        return 'unconfirmed', 'started', 'Grasp attempted. Pickup unconfirmed.'
    if primitive in PLACEMENTS:
        if completed and (motor.get('local_adjustment') or {}).get('operation_committed') is not False:
            return 'success', 'completed', f'Placement succeeded {PLACEMENTS[primitive]} the selected target.'
        if raw.get('ok') is False:
            return 'failed', 'incomplete', ERROR_MESSAGES.get(code) or 'Placement failed.'
    if primitive == 'release' and previous_hand == 'holding' and hand == 'empty':
        return 'success', 'completed', 'The gripper released its load.'
    if dispatched is True:
        return 'unconfirmed', 'started', 'Action started. Physical result unconfirmed.'
    return 'unconfirmed', 'unknown', 'Physical result unconfirmed.'
