"""Door payload boundary cases from Yujie's rc2 tests."""
import json
import types
from types import SimpleNamespace as NS
from unittest.mock import patch

import pytest
import torch

from manipulation_agent.contracts import SkillError
from manipulation_agent.executors.carry import ControlledCarry


def _fake_transform_module():
    mod = types.ModuleType('omnigibson.utils.transform_utils')
    mod.relative_pose_transform = lambda cp, cq, pp, pq: (cp - pp, cq.clone())
    mod.pose_transform = lambda pp, pq, rp, rq: (pp + rp, rq.clone())
    mod.quat2mat = lambda q: torch.eye(3)
    mod.euler2quat = lambda e: torch.tensor([0., 0., 0., 1.])
    mod.quat_multiply = lambda a, b: b.clone()
    return mod


def _fake_og_modules():
    og_mod = types.ModuleType('omnigibson')
    states_mod = types.ModuleType('omnigibson.object_states')
    open_mod = types.ModuleType('omnigibson.object_states.open_state')

    class Open:
        pass

    class ToggledOn:
        pass

    class Inside:
        pass

    def _compute_joint_threshold(joint, direction):
        closed_end = joint.lower_limit if direction == 1 else joint.upper_limit
        open_end = joint.upper_limit if direction == 1 else joint.lower_limit
        threshold = 0.95 * closed_end + 0.05 * open_end
        return threshold, open_end, closed_end

    def _is_in_range(pos, threshold, range_end):
        return pos > threshold if range_end > threshold else pos < threshold

    states_mod.Open = Open
    states_mod.ToggledOn = ToggledOn
    states_mod.Inside = Inside
    open_mod._compute_joint_threshold = _compute_joint_threshold
    open_mod._is_in_range = _is_in_range
    utils_mod = types.ModuleType('omnigibson.utils')
    t_mod = _fake_transform_module()
    utils_mod.transform_utils = t_mod
    og_mod.object_states = states_mod
    og_mod.utils = utils_mod
    og_mod.__path__ = []
    states_mod.__path__ = []
    utils_mod.__path__ = []
    return {
        'omnigibson': og_mod,
        'omnigibson.object_states': states_mod,
        'omnigibson.object_states.open_state': open_mod,
        'omnigibson.utils': utils_mod,
        'omnigibson.utils.transform_utils': t_mod,
    }, Open, Inside


def _payload_fixture(tmp_path):
    mods, OpenCls, InsideCls = _fake_og_modules()
    base_lo = torch.tensor([8.1, -2.1, 0.7])
    base_hi = torch.tensor([8.9, -1.4, 1.4])
    base_link = NS(prim_path='/World/scene_0/oven_ffitak_0/base_link', is_meta_link=False, aabb=(base_lo, base_hi))
    rack_pos = torch.tensor([8.5, -1.75, 1.0])
    rack_ori = torch.tensor([0., 0., 0., 1.])
    rack_link = NS(
        prim_path='/World/scene_0/oven_ffitak_0/rack2',
        is_meta_link=False,
        get_position_orientation=lambda: (rack_pos.clone(), rack_ori.clone()),
    )
    container = NS(
        name='oven_ffitak_0',
        root_link_name='base_link',
        links={'base_link': base_link, 'rack2': rack_link},
        aabb=(base_lo, base_hi),
    )

    def make_item(name, init_pos, half=(0.06, 0.06, 0.02)):
        state = {
            'pos': torch.tensor(init_pos, dtype=torch.float32),
            'ori': torch.tensor([0., 0., 0., 1.], dtype=torch.float32),
            'vel': torch.zeros(3, dtype=torch.float32),
            'inside': True,
        }
        half_t = torch.tensor(half, dtype=torch.float32)

        class Item:
            pass

        item = Item()
        item.name = name
        item.get_position_orientation = lambda: (state['pos'].clone(), state['ori'].clone())
        item.get_linear_velocity = lambda: state['vel'].clone()
        item.states = {InsideCls: NS(get_value=lambda target: state['inside'])}
        item._state = state
        type(item).aabb = property(lambda self: (state['pos'] - half_t, state['pos'] + half_t))
        return item

    backend = ControlledCarry()
    backend.torch = torch
    backend.output = tmp_path
    backend.steps = 131
    return backend, container, rack_link, make_item, mods


def test_verify_container_payload_waives_zero_displacement_boundary_flip(tmp_path):
    backend, oven, rack, make_item, mods = _payload_fixture(tmp_path)
    fish = make_item('c2_fish', [8.50275, -1.76205, 1.05076])
    rel = (fish._state['pos'] - rack.get_position_orientation()[0], torch.tensor([0., 0., 0., 1.]))
    payload = [(fish, rack, rel)]

    # Reproduces C2 r4 step 89: native Inside flips False with ~1e-6 m displacement & near-zero velocity inside oven.
    fish._state['inside'] = False
    fish._state['pos'] = fish._state['pos'] + torch.tensor([0.0, 0.0, 1e-6])
    fish._state['vel'] = torch.tensor([3.4e-5, 1.5e-5, -2.8e-5])

    with patch.dict('sys.modules', mods):
        backend._verify_container_payload(oven, payload, stage='articulation_contents_unconfirmed')

    records = [json.loads(line) for line in (tmp_path / 'carry_diagnostics.jsonl').read_text().splitlines()]
    assert len(records) == 1
    assert records[0]['event'] == 'container_payload_boundary_unmoved_waived'
    waived = records[0]['waived_contents'][0]
    assert waived['object'] == 'c2_fish'
    assert waived['near_boundary_unmoved'] is True
    assert waived['aabb_center_in_container_body'] is True
    assert waived['displacement_m'] <= 0.01


@pytest.mark.parametrize('case', ['displaced_5cm', 'moving_fast', 'outside_body'])
def test_verify_container_payload_still_rejects_real_displacement_or_escape(tmp_path, case):
    backend, oven, rack, make_item, mods = _payload_fixture(tmp_path)
    init = [8.50, -1.76, 1.05] if case != 'outside_body' else [8.50, -1.20, 1.05]
    fish = make_item('c2_fish', init)
    rel = (fish._state['pos'] - rack.get_position_orientation()[0], torch.tensor([0., 0., 0., 1.]))
    payload = [(fish, rack, rel)]

    fish._state['inside'] = False
    if case == 'displaced_5cm':
        fish._state['pos'] = fish._state['pos'] + torch.tensor([0.0, 0.05, 0.0])  # pushed 5 cm by closing door
    elif case == 'moving_fast':
        fish._state['vel'] = torch.tensor([0.0, 0.2, 0.0])  # still flying at 0.2 m/s
    elif case == 'outside_body':
        # Zero displacement relative to initial pos, but center is outside oven base_link AABB!
        fish._state['pos'] = fish._state['pos'] + torch.tensor([0.0, 0.0, 1e-6])

    with patch.dict('sys.modules', mods):
        with pytest.raises(SkillError, match='Operation displaced existing contents') as exc_info:
            backend._verify_container_payload(oven, payload, stage='articulation_contents_unconfirmed')
    assert exc_info.value.code == 'postcondition_error'
    assert exc_info.value.stage == 'articulation_contents_unconfirmed'

    records = [json.loads(line) for line in (tmp_path / 'carry_diagnostics.jsonl').read_text().splitlines()]
    assert any(r['event'] == 'container_payload_violation' for r in records)


def test_verify_container_payload_mixed_waived_and_displaced_still_raises(tmp_path):
    backend, oven, rack, make_item, mods = _payload_fixture(tmp_path)
    fish = make_item('c2_fish', [8.50, -1.76, 1.05])
    tray = make_item('c2_tray', [8.40, -1.76, 1.08])
    r0 = rack.get_position_orientation()[0]
    payload = [
        (fish, rack, (fish._state['pos'] - r0, torch.tensor([0., 0., 0., 1.]))),
        (tray, rack, (tray._state['pos'] - r0, torch.tensor([0., 0., 0., 1.]))),
    ]

    fish._state['inside'] = False
    fish._state['pos'] = fish._state['pos'] + torch.tensor([0.0, 0.0, 1e-6])
    tray._state['inside'] = False
    tray._state['pos'] = tray._state['pos'] + torch.tensor([0.0, 0.05, 0.0])  # real 5 cm displacement

    with patch.dict('sys.modules', mods):
        with pytest.raises(SkillError, match='Operation displaced existing contents'):
            backend._verify_container_payload(oven, payload, stage='articulation_contents_unconfirmed')

    records = [json.loads(line) for line in (tmp_path / 'carry_diagnostics.jsonl').read_text().splitlines()]
    events = {r['event']: r for r in records}
    assert 'container_payload_boundary_unmoved_waived' in events
    assert 'container_payload_violation' in events
    assert [d['object'] for d in events['container_payload_boundary_unmoved_waived']['waived_contents']] == ['c2_fish']
    assert [d['object'] for d in events['container_payload_violation']['escaped_contents']] == ['c2_tray']

def test_support_frames_resolve_all_inside_items_without_moving_a_neighbor(tmp_path):
    backend, cabinet, rack, make_item, mods = _payload_fixture(tmp_path)
    # Both objects rest just outside the asset's annotated fillable volume.
    volume = NS(is_meta_link=True, meta_link_type='fillable',
                check_points_in_volume=lambda p: torch.tensor([False]))
    cabinet.links['volume'] = volume
    cabinet.aabb = cabinet.links['base_link'].aabb
    cabinet.n_joints = 1
    plate = make_item('plate', [8.50,-1.76,1.05])
    bowl = make_item('bowl', [8.50,-1.76,1.10])
    neighbor = make_item('beside', [8.51,-1.76,1.08])
    for item in [plate, bowl, neighbor]:
        item.fixed_base = False
    neighbor._state['inside'] = False
    backend.robot = object()
    backend.env = NS(scene=NS(objects=[plate, bowl, neighbor]))
    with patch.dict('sys.modules', mods), patch('manipulation_agent.executors.container_support.support_frames',
              return_value={plate:rack, bowl:rack}) as supports:
        rows = backend._container_payload(cabinet)
    supports.assert_called_once_with(backend, cabinet, [plate, bowl])
    assert [(obj, anchor) for obj, anchor, _ in rows] == [(plate,rack),(bowl,rack)]
