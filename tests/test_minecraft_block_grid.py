import base64

import pytest

from manipulation_agent.executors.minecraft import block_grid as bg

S = bg.BLOCKS | bg.STAND   # a full solid block
A = 0                      # air


def flat_world(nx=7, nz=7, floor_y=0, height=4):
    """Solid floor at y=floor_y, air above."""
    layers = []
    for y in range(height):
        layers.append([[S if y == floor_y else A for _ in range(nx)] for _ in range(nz)])
    return layers


def test_from_probe_round_trip():
    raw = bytes([S, A, A, A])
    grid = bg.BlockGrid.from_probe({"origin": [5, 60, -2], "size": [1, 4, 1], "order": "y,z,x",
                                    "cells": base64.b64encode(raw).decode()})
    assert grid.code(5, 60, -2) == S
    assert grid.code(5, 61, -2) == A
    assert grid.code(6, 60, -2) == bg.UNLOADED       # outside the grid
    assert grid.standable(5, 61, -2)


def test_straight_walk_length_and_ticks():
    grid = bg.BlockGrid.from_layers((0, 0, 0), flat_world())
    path = grid.plan((0, 1, 0), [(4, 1, 0)])
    assert path[0] == (0, 1, 0) and path[-1] == (4, 1, 0)
    assert bg.path_length(path) == pytest.approx(4.0)
    assert bg.walking_ticks(path) == 19        # 4 m / 4.317 m/s * 20 = 18.5 -> 19


def test_diagonal_is_shorter_than_manhattan():
    grid = bg.BlockGrid.from_layers((0, 0, 0), flat_world())
    path = grid.plan((0, 1, 0), [(3, 1, 3)])
    assert bg.path_length(path) == pytest.approx(3 * 2 ** 0.5)


def test_wall_forces_detour_and_no_corner_cutting():
    layers = flat_world()
    for z in range(0, 5):               # wall at x=3, z=0..4, two blocks high
        layers[1][z][3] = S
        layers[2][z][3] = S
    grid = bg.BlockGrid.from_layers((0, 0, 0), layers)
    path = grid.plan((1, 1, 0), [(5, 1, 0)])
    assert path is not None
    assert all(c[0] != 3 or c[2] >= 5 for c in path)
    assert bg.path_length(path) > 4.0


def test_one_block_step_up_needs_head_room():
    layers = flat_world(height=5)
    layers[1][0][2] = S                 # a one-block step at x=2 (z=0)
    grid = bg.BlockGrid.from_layers((0, 0, 0), layers)
    path = grid.plan((1, 1, 0), [(2, 2, 0)])
    assert path == [(1, 1, 0), (2, 2, 0)]
    layers[3][0][1] = S                 # ceiling over the start: no room to jump
    grid = bg.BlockGrid.from_layers((0, 0, 0), layers)
    path = grid.plan((1, 1, 0), [(2, 2, 0)])
    assert path is None or path[1] != (2, 2, 0) or len(path) > 2


def test_fence_cannot_be_stepped_onto_and_lava_is_avoided():
    layers = flat_world(nx=5, nz=1)
    layers[1][0][2] = bg.BLOCKS | bg.STAND | bg.TALL     # fence across a 1-wide corridor
    grid = bg.BlockGrid.from_layers((0, 0, 0), layers)
    assert grid.plan((0, 1, 0), [(4, 1, 0)]) is None
    layers = flat_world(nx=5, nz=1)
    layers[0][0][2] = bg.LIQUID | bg.HARM                # lava pool in the floor
    grid = bg.BlockGrid.from_layers((0, 0, 0), layers)
    assert not grid.standable(2, 1, 0)


def test_drop_down_up_to_three_blocks():
    layers = [[[S, S]], [[S, A]], [[S, A]], [[S, A]], [[A, A]], [[A, A]]]   # ground y=0; pillar x=0 up to y=3
    grid = bg.BlockGrid.from_layers((0, 0, 0), layers)
    path = grid.plan((0, 4, 0), [(1, 1, 0)])
    assert path == [(0, 4, 0), (1, 1, 0)]


def test_open_door_is_passable_closed_door_is_not():
    layers = flat_world(nx=3, nz=1)
    door = bg.BLOCKS | bg.OPENABLE
    layers[1][0][1] = door
    layers[2][0][1] = door
    grid = bg.BlockGrid.from_layers((0, 0, 0), layers)
    assert grid.plan((0, 1, 0), [(2, 1, 0)]) is None
    layers[1][0][1] = door | bg.OPEN
    layers[2][0][1] = door | bg.OPEN
    grid = bg.BlockGrid.from_layers((0, 0, 0), layers)
    assert grid.plan((0, 1, 0), [(2, 1, 0)]) == [(0, 1, 0), (1, 1, 0), (2, 1, 0)]


def test_wading_costs_more_than_walking():
    layers = flat_world(nx=5, nz=1)
    for x in range(5):
        layers[1][0][x] = bg.LIQUID     # shallow water at feet level
    grid = bg.BlockGrid.from_layers((0, 0, 0), layers)
    path = grid.plan((0, 1, 0), [(4, 1, 0)])
    assert bg.walking_ticks(path, grid) > bg.walking_ticks(path)


def test_stances_near_respects_reach():
    grid = bg.BlockGrid.from_layers((0, 0, 0), flat_world())
    stances = grid.stances_near((3.5, 1.5, 3.5), reach=1.5)
    assert stances and all(abs(x - 3) <= 1 and abs(z - 3) <= 1 for x, _, z in stances)
