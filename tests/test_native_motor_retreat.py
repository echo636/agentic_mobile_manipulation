import json
import math
from types import MethodType, SimpleNamespace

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
    def quat():
        return (0, 0, math.sin(yaw / 2), math.cos(yaw / 2))
    b = SimpleNamespace(env=SimpleNamespace(scene=SimpleNamespace(objects=[], trav_map=trav)),
                        local_limits=SimpleNamespace(floor_click_snap_m=.3),
                        robot=SimpleNamespace(get_position_orientation=lambda: (position.clone(), quat()),
                                              reset_joint_pos_aabb_extent=torch.tensor([.4, .3, 1.])),
                        arm_executor='astra', astra_control_scope='whole-body', deadline=SimpleNamespace(check=lambda: None),
                        steps=0, torch=torch, navigation_distance=0., output=tmp_path,
                        og=SimpleNamespace(sim=SimpleNamespace(get_sim_step_dt=lambda: 1/30)))
    def drive(cmd, *, after_base_step):
        nonlocal yaw
        assert cmd['targets'] == []
        delta = cmd['base_delta']
        c, s = math.cos(yaw), math.sin(yaw)
        forward, left = delta['forward_m'], delta['left_m']
        assert left == 0
        assert not (forward and delta['yaw_rad'])
        for _ in range(cmd['ticks']):
            if moves:
                position[0] += (c * forward - s * left) / cmd['ticks']
                position[1] += (s * forward + c * left) / cmd['ticks']
                yaw += delta['yaw_rad'] / cmd['ticks']
            b.steps += 1
            after_base_step()
    b.joint_arm = SimpleNamespace(move=drive)
    b._execute_base_path = MethodType(RGBBackend._execute_base_path, b)
    target = SimpleNamespace(get_position_orientation=lambda: (torch.tensor([.275, .025, 0.]), None))
    return b, target, position


def test_native_navigate_physically_retreats_then_follows_planned_route(tmp_path):
    backend, target, _ = native_map_backend(tmp_path)
    result = RGBBackend._navigate(backend, target, 1000)
    assert result['nav_status'] == 'reached'
    assert result['steps'] == backend.steps > result['clearance_exit_steps'] + 1
    assert result['physical_controller']
    assert backend.navigation_distance == pytest.approx(result['actual_path_distance_m'])
    assert result['actual_path_distance_m'] == pytest.approx(.7, abs=.001)
    plan = json.loads((tmp_path / 'navigation_plans.jsonl').read_text())
    assert plan['clearance_exit_motor'] == 'native_planar_drive'
    assert plan['clearance_exit_execution']['actual_path_distance_m'] > .1


def test_retreat_does_not_move_for_unreachable_destination_or_blocked_center(tmp_path):
    backend, target, position = native_map_backend(tmp_path, has_route=False)
    with pytest.raises(SkillError) as unreachable:
        RGBBackend._navigate(backend, target, 1000)
    assert unreachable.value.code == 'navigation_unreachable' and backend.steps == 0
    position[0] = -.575
    with pytest.raises(SkillError) as inside_wall:
        RGBBackend._navigate(backend, target, 1000)
    assert inside_wall.value.code == 'navigation_invalid_start' and backend.steps == 0


def test_retreat_stall_never_commits_symbolic_endpoint(tmp_path):
    backend, target, position = native_map_backend(tmp_path, moves=False)
    with pytest.raises(SkillError) as stalled:
        RGBBackend._navigate(backend, target, 1000)
    assert stalled.value.changed and stalled.value.code == 'navigation_stalled'
    assert backend.steps > 0 and float(position[0]) == pytest.approx(-.425)

def test_bend_and_in_place_turn_crossing_pi(tmp_path):
    backend, _, position = native_map_backend(tmp_path)
    x, y = position[:2].tolist()
    result = backend._execute_base_path([(x, y), (x+.2, y), (x+.2, y+.2)], 3., 1000)
    ticks = [row for row in map(json.loads, (tmp_path/'base_motion.jsonl').read_text().splitlines())
             if row['event'] == 'tick']
    assert len(ticks) == result['steps'] > 2
    assert any(math.dist(row['actual_xy'], (x+.2, y)) < .001 for row in ticks)
    assert result['actual_path_distance_m'] == pytest.approx(.4, abs=.001)
    rotation = RGBBackend._turn(backend, 45, 1000)
    assert rotation['steps'] > 1 and rotation['actual_turn_rad'] == pytest.approx(math.pi / 4)
    assert rotation['actual_path_distance_m'] < .001
    inverse = RGBBackend._turn(backend, -45, 1000)
    assert inverse['actual_turn_rad'] == pytest.approx(math.pi / 4)


def test_side_goal_turns_before_driving_and_finishes_at_requested_heading(tmp_path):
    b, _, position = native_map_backend(tmp_path)
    x, y = position[:2].tolist()
    result = b._execute_base_path([(x, y), (x+.5, y)], math.pi/2, 1000)
    commands = [r for r in map(json.loads, (tmp_path/'base_motion.jsonl').read_text().splitlines())
                if r['event'] == 'command']
    assert commands[0]['yaw_rad'] < 0 and commands[-1]['yaw_rad'] > 0
    assert sum(c['forward_m'] for c in commands) == pytest.approx(.5, abs=.001)
    assert result['actual_turn_rad'] == pytest.approx(math.pi)


def test_partial_budget_keeps_executed_distance_and_pose(tmp_path):
    b, _, position = native_map_backend(tmp_path)
    start = position[:2].tolist()
    goal = [start[0]+1, start[1]]
    def interrupt(cmd, *, after_base_step):
        position[0] += .01
        b.steps += 1
        after_base_step()
    b.joint_arm.move = interrupt
    with pytest.raises(SkillError) as exc:
        b._execute_base_path([start, goal], 0., 2)
    assert exc.value.changed and exc.value.code == 'action_timeout'
    assert b.steps == 2 and b.navigation_distance == pytest.approx(.02)
    assert math.dist(position[:2], goal) > .97
    assert json.loads((tmp_path/'base_motion.jsonl').read_text().splitlines()[-1])['event'] == 'failed'
