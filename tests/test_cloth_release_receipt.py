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
    _, status, _ = classify('place_on_top', raw, 'unavailable', 'unavailable')
    assert (status == 'release_executed') is released
