import json
import math
from types import SimpleNamespace

import numpy as np
import pytest

from manipulation_agent.contracts import SkillError
from manipulation_agent.executors.omnigibson_rgb import RGBBackend


def native_map_backend(tmp_path, *, moves=True, has_route=True):
    import cv2
    import torch

    # A wall along the left edge. Three cells of its padding are raw free floor.
    raw = np.full((30, 30), 255, dtype='uint8')
    raw[:, :5] = 0
    occupancy = cv2.erode(raw, np.ones((9, 9), dtype='uint8'))
    def cell(xy):
        return torch.flip((xy / .05 + 15).int(), [0])
    def world(cells):
        return torch.flip((cells - 15) * .05, [-1])
    def shortest_path(floor, start, end, **kwargs):
        assert occupancy[tuple(cell(start).tolist())]
        return (torch.stack((start, end)), (end - start).norm()) if has_route else (None, None)
    trav = SimpleNamespace(floor_heights=[0.], map_resolution=.05, floor_map=[torch.tensor(raw)],
                           _erode_trav_map=lambda *a, **kw: torch.tensor(occupancy),
                           world_to_map=cell, map_to_world=world, get_shortest_path=shortest_path)
    position = torch.tensor([-.425, .025, 0.])
    yaw = math.pi / 2
    quat = (0, 0, math.sin(yaw / 2), math.cos(yaw / 2))
    b = SimpleNamespace(env=SimpleNamespace(scene=SimpleNamespace(objects=[], trav_map=trav)),
                        local_limits=SimpleNamespace(floor_click_snap_m=.3),
                        robot=SimpleNamespace(get_position_orientation=lambda: (position.clone(), quat),
                                              reset_joint_pos_aabb_extent=torch.tensor([.4, .3, 1.])),
                        astra_control_scope='whole-body', deadline=SimpleNamespace(check=lambda: None),
                        steps=0, torch=torch, navigation_distance=0., output=tmp_path,
                        og=SimpleNamespace(sim=SimpleNamespace(get_sim_step_dt=lambda: 1/30)))
    def drive(cmd):
        assert cmd['targets'] == [] and cmd['base_delta']['yaw_rad'] == 0.
        delta = cmd['base_delta']
        if moves:
            position[0] -= delta['left_m']
            position[1] += delta['forward_m']
        b.steps += cmd['ticks']
    b.joint_arm = SimpleNamespace(move=drive)
    def transfer(points, yaw, budget):
        assert occupancy[tuple(cell(position[:2]).tolist())] and budget > 0
        length = math.dist(points[0], points[-1])
        position[:2] = torch.tensor(points[-1])
        b.steps += 1
        return dict(steps=1, motion_steps=1, actual_path_distance_m=length, planned_route_distance_m=length)
    b._execute_base_path = transfer
    target = SimpleNamespace(get_position_orientation=lambda: (torch.tensor([.275, .025, 0.]), None))
    return b, target, position


def test_native_navigate_physically_retreats_before_planned_transfer(tmp_path):
    backend, target, _ = native_map_backend(tmp_path)
    result = RGBBackend._navigate(backend, target, 100)
    assert result['nav_status'] == 'reached'
    assert result['steps'] == result['clearance_exit_steps'] + 1 == backend.steps
    assert result['actual_path_distance_m'] == pytest.approx(.7)
    plan = json.loads((tmp_path / 'navigation_plans.jsonl').read_text())
    assert plan['clearance_exit_motor'] == 'native_planar_drive'
    assert plan['clearance_exit_execution']['measured_segment_distance_m'] > .1


def test_retreat_does_not_move_for_unreachable_destination_or_blocked_center(tmp_path):
    backend, target, position = native_map_backend(tmp_path, has_route=False)
    with pytest.raises(SkillError) as unreachable:
        RGBBackend._navigate(backend, target, 100)
    assert unreachable.value.code == 'navigation_unreachable' and backend.steps == 0
    position[0] = -.575
    with pytest.raises(SkillError) as inside_wall:
        RGBBackend._navigate(backend, target, 100)
    assert inside_wall.value.code == 'navigation_invalid_start' and backend.steps == 0


def test_retreat_stall_never_commits_symbolic_endpoint(tmp_path):
    backend, target, position = native_map_backend(tmp_path, moves=False)
    with pytest.raises(SkillError) as stalled:
        RGBBackend._navigate(backend, target, 100)
    assert stalled.value.changed and stalled.value.code == 'navigation_invalid_start'
    assert backend.steps > 0 and float(position[0]) == pytest.approx(-.425)
