import sys
from types import SimpleNamespace, ModuleType
from unittest.mock import Mock

import pytest

from manipulation_agent.agent.action_outcome import classify
from manipulation_agent.contracts import SkillError
from manipulation_agent.executors import placement_residents, placement_transaction
from manipulation_agent.executors.carry import ControlledCarry, suppress_slicing_rules
from manipulation_agent.observations.boundary import public_execution_error


@pytest.mark.parametrize(('enabled', 'released', 'restored', 'expected'), [
    (False, True, True, 'released_placement_unconfirmed'),
    (True, False, True, 'released_placement_unconfirmed'),
    (True, True, True, 'released_rolled_back'),
    (True, True, False, 'rollback_unconfirmed'),
])
def test_public_result_matches_actual_release_and_restore(monkeypatch, enabled, released, restored, expected):
    backend = SimpleNamespace()
    held = object()
    backend._get_held = Mock(side_effect=[held, None if released else held])
    backend._carry_contents = []
    backend._placement_record = Mock()
    backend._place_state_once = Mock(side_effect=SkillError('postcondition_error', 'internal name',
                                     changed=True, stage='released_placement_unconfirmed'))
    monkeypatch.setenv('MAS_PLACE_TRANSACTIONAL', 'on' if enabled else 'off')
    monkeypatch.setattr(placement_transaction, 'snapshot', Mock(return_value={'held': held}))
    repair = Mock(return_value=(restored, None if restored else 'grasp_not_restored'))
    monkeypatch.setattr(placement_transaction, 'restore', repair)
    with pytest.raises(SkillError) as caught:
        ControlledCarry._place_state(backend, 'place_inside', object(), 3, None)
    assert repair.call_count == int(enabled and released)
    assert caught.value.stage == expected
    public = public_execution_error(caught.value)
    assert 'internal name' not in public['message']
    if expected in ('released_rolled_back', 'rollback_unconfirmed'):
        outcome, status, msg = classify('place_inside', {'ok': False, 'error': public}, 'unavailable', 'unavailable')
        assert outcome == 'failed'
        assert status == ('not_placed' if restored else 'incomplete')


@pytest.mark.parametrize(('inside', 'offset', 'orientation', 'disturbed'), [
    (True, .01, (0,0,0,1), False), (True, .18, (0,0,0,1), True),
    (False, .01, (0,0,0,1), True), (True, 0., (1,0,0,0), True),
])
def test_flat_items_are_checked_after_another_release(monkeypatch, inside, offset, orientation, disturbed):
    mod = ModuleType('omnigibson.object_states')
    mod.Inside = object()
    monkeypatch.setitem(sys.modules, mod.__name__, mod)
    item = SimpleNamespace(name='dish', states={mod.Inside: SimpleNamespace(get_value=lambda _: inside)},
                           get_position_orientation=lambda: ((0,0,0),(0,0,0,1)))
    saved = placement_residents.snapshot([(item, None, None)])
    item.get_position_orientation = lambda: ((offset,0,0), orientation)
    assert bool(placement_residents.displaced(object(), saved)) is disturbed


def test_placing_knife_keeps_cooking_active_and_restores_cutting_on_error(monkeypatch):
    mod = ModuleType('omnigibson.transition_rules')
    mod.DicingRule, mod.SlicingRule = type('Dice', (), {}), type('Slice', (), {})
    monkeypatch.setitem(sys.modules, mod.__name__, mod)
    cut, dice, cook = mod.SlicingRule(), mod.DicingRule(), object()
    api = SimpleNamespace(active_rules={cut, dice, cook})
    backend = SimpleNamespace(env=SimpleNamespace(scene=SimpleNamespace(transition_rule_api=api)))
    with pytest.raises(RuntimeError):
        with suppress_slicing_rules(backend):
            assert api.active_rules == {cook}
            raise RuntimeError('release failed')
    assert api.active_rules == {cut, dice, cook}

@pytest.mark.parametrize('ejected', [True, False])
def test_place_inside_verifies_previous_resident_after_last_step(monkeypatch, ejected):
    import torch
    from manipulation_agent.executors import inside_sampling
    from manipulation_agent.executors.placement import CheckedPlacement
    states = ModuleType('omnigibson.object_states')
    states.Inside = object()
    monkeypatch.setitem(sys.modules, states.__name__, states)
    pos, quat = torch.zeros(3), torch.tensor([0., 0., 0., 1.])
    held, resident, target = Mock(), Mock(), Mock()
    target.links = {'bin': SimpleNamespace(is_meta_link=True, meta_link_type='fillable')}
    held.states = {states.Inside: Mock(get_value=Mock(return_value=True))}
    held.get_position_orientation.return_value = (pos, quat)
    resident.get_position_orientation.return_value = (pos, quat)
    resident_state = Mock(get_value=Mock(return_value=True))
    resident.states = {states.Inside: resident_state}
    backend = Mock()
    backend.sampling_physics_steps = 0
    backend._get_held.return_value = held
    backend._carry_contents = []
    backend._container_payload.return_value = [(resident, None, None)]
    def last_step(_):
        resident_state.get_value.return_value = not ejected
    backend._step.side_effect = last_step
    monkeypatch.setattr(inside_sampling, 'select_inside_release', lambda *a, **k: {'pose':(pos,quat)})
    if ejected:
        with pytest.raises(SkillError) as error:
            CheckedPlacement._checked_place_inside(backend, target, 10)
        assert error.value.stage == 'released_inside_payload_unconfirmed'
    else:
        assert CheckedPlacement._checked_place_inside(backend, target, 10)['primitive'] == 'place_inside'
    backend._carry_detach.assert_called_once()
    backend._step.assert_called_once()


def test_transaction_restore_checks_identities_and_reestablishes_grasp(monkeypatch):
    import torch
    import numpy as np
    from manipulation_agent.executors import particle_payload
    obj = object()
    scene = SimpleNamespace(objects=[obj])
    sim = Mock(scenes=[scene])
    monkeypatch.setattr(particle_payload, 'snapshot_particle_state', lambda *_: [])
    monkeypatch.setattr(particle_payload, 'restore_particle_state', lambda *_: None)
    backend = SimpleNamespace(og=SimpleNamespace(sim=sim), torch=torch, _get_held=lambda: obj,
                              _grasped_payload=(obj, []), frames_revision=1)
    snap = placement_transaction.snapshot(backend)
    backend._grasped_payload = None
    scene.objects.append(object())
    assert placement_transaction.restore(backend, snap) == (False,'scene_objects_changed')
    sim.load_state.assert_not_called()
    scene.objects.pop()
    numpy_state = np.random.get_state()
    assert placement_transaction.restore(backend, snap) == (True,None)
    assert np.array_equal(numpy_state[1], np.random.get_state()[1])
    assert backend._grasped_payload[0] is obj
    assert backend.frames_revision == -1
    backend._get_held = lambda: None
    assert placement_transaction.restore(backend, snap) == (False,'grasp_not_restored')
