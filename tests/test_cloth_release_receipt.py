"""A cloth release can be confirmed independently of where the cloth lands."""
import sys
from types import SimpleNamespace, ModuleType
from unittest.mock import Mock, patch

import pytest

from manipulation_agent.agent.action_outcome import classify
from manipulation_agent.contracts import SkillError
from manipulation_agent.executors.cloth_actions import CheckedClothActions


@pytest.mark.parametrize('released', [True, False])
def test_cloth_missing_support_after_release(released):
    states = ModuleType('omnigibson.object_states')
    states.NextTo, states.OnTop = object(), object()
    held = Mock()
    held.states = {states.OnTop: Mock(get_value=Mock(return_value=False))}
    backend = Mock()
    backend._carry_contents = []
    backend._surface_candidates.return_value = [{'pose': (Mock(), Mock()), 'index': 0}]
    backend._get_held.return_value = None if released else held
    with patch.dict(sys.modules, {'omnigibson.object_states': states}), pytest.raises(SkillError) as err:
        CheckedClothActions._place_cloth_surface(backend, 'place_on_top', held, SimpleNamespace(name='table'), 1, None)
    backend._carry_detach.assert_called_once()
    backend._step.assert_called_once()
    stage = err.value.stage
    assert stage == ('released_placement_unconfirmed' if released else None)
    raw = {'ok': False, 'error': {'code': 'postcondition_error', 'stage': stage},
           'manipulation_command': {'source': 'manipulation_controller','dispatched': True}}
    outcome, status, _ = classify('place_on_top', raw, 'unavailable', 'unavailable')
    assert outcome == 'failed'
    assert (status == 'failed_after_release') is released


def test_heavy_rigid_grasp_is_rejected_before_the_object_moves():
    from manipulation_agent.evidence_server import public_result
    from manipulation_agent.executors.carry import ControlledCarry
    from manipulation_agent.observations.boundary import public_execution_error

    constants = ModuleType('omnigibson.utils.constants')
    constants.PrimType = SimpleNamespace(CLOTH='cloth')
    modules = {'omnigibson.utils': SimpleNamespace(transform_utils=Mock()), 'omnigibson.utils.constants': constants}
    backend, obj = Mock(), Mock(prim_type='rigid', root_link_name='base_link')
    backend._get_held.return_value = None
    backend.robot._get_assisted_grasp_joint_type.return_value = None
    with patch.dict(sys.modules, modules), pytest.raises(SkillError) as exc:
        ControlledCarry._grasp_state(backend, obj, 1, None)
    backend.robot._get_assisted_grasp_joint_type.assert_called_once_with(obj, 'base_link')
    obj.set_position_orientation.assert_not_called()
    backend.robot._establish_grasp.assert_not_called()
    for feedback in (True, False):
        receipt = public_result('act', {'primitive': 'grasp'}, {'ok': False, 'error': public_execution_error(exc.value)},
                                controller_feedback=feedback)
        assert receipt['ok'] is False
        assert 'load limit' in receipt['effect']['message']
