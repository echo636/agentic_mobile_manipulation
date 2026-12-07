from types import SimpleNamespace

import numpy as np
import pytest
import torch

from manipulation_agent.executors.inside_sampling import select_inside_release


def test_select_inside_release_tight_headroom_fallback_avoids_upper_rack_overlap(monkeypatch):
    """When normal +2.53 cm drop clearance collides with an upper rack (z_top > 1.064),
    tight-headroom fallback lowers the support proposal to +3 mm clearance and achieves overlap=0."""
    import sys
    import types

    # Provide lightweight stub for omnigibson.utils.transform_utils if omnigibson is unavailable in CPU pytest
    if "omnigibson.utils.transform_utils" not in sys.modules:
        og = types.ModuleType("omnigibson")
        og_utils = types.ModuleType("omnigibson.utils")
        monkeypatch.setitem(sys.modules, "omnigibson", og)
        monkeypatch.setitem(sys.modules, "omnigibson.utils", og_utils)
        tu = types.ModuleType("omnigibson.utils.transform_utils")
        tu.quat2mat = lambda q: torch.eye(3, dtype=q.dtype, device=q.device)
        tu.euler2quat = lambda e: torch.tensor([0.0, 0.0, 0.0, 1.0], dtype=e.dtype, device=e.device)
        tu.quat_multiply = lambda a, b: b
        og.utils = og_utils
        og_utils.transform_utils = tu
        monkeypatch.setitem(sys.modules, "omnigibson.utils.transform_utils", tu)

    monkeypatch.setattr("manipulation_agent.executors.closure_clearance.closed_geometry_proposals", lambda b, t: None)
    monkeypatch.setattr("manipulation_agent.executors.closure_clearance.closed_geometry_overlap", lambda *a, **k: 0.0)
    monkeypatch.setattr("manipulation_agent.executors.particle_payload.particle_bounds", lambda *a, **k: [])

    class _FakeVolume:
        is_meta_link = True
        meta_link_type = "fillable"
        prim_path = "/World/scene_0/oven_ffitak_0/fillable"
        visual_aabb = (torch.tensor([8.20, -1.95, 0.91]), torch.tensor([8.66, -1.55, 1.40]))
        visual_boundary_points_world = torch.tensor([
            [8.20, -1.95, 0.91], [8.66, -1.95, 0.91], [8.20, -1.55, 0.91], [8.66, -1.55, 0.91],
            [8.20, -1.95, 1.40], [8.66, -1.95, 1.40], [8.20, -1.55, 1.40], [8.66, -1.55, 1.40],
        ])

        def get_position_orientation(self):
            return torch.tensor([8.43, -1.75, 1.15]), torch.tensor([0.0, 0.0, 0.0, 1.0])

        def check_points_in_volume(self, pts):
            return torch.ones(len(pts), dtype=torch.bool)

    # Dish height 0.098 m (half = 0.049 m), sitting on lower rack at z = 0.959 m:
    # - normal clearance (+0.0253 m): center z = 1.0333 -> top = 1.0823 > rack1 bottom (1.064) -> overlap = 1!
    # - tight clearance (+0.003 m): center z = 1.011 -> top = 1.060 < rack1 bottom (1.064) -> overlap = 0!
    class _FakeHeld:
        name = "c2_fish"
        orientations = {"rest": {"rotation": [0.0, 0.0, 0.0, 1.0], "prob": 1.0}}
        links = {}

        def get_position_orientation(self):
            return torch.tensor([0.0, 0.0, 0.0]), torch.tensor([0.0, 0.0, 0.0, 1.0])

    class _FakeTarget:
        name = "oven_ffitak_0"
        links = {"fillable": _FakeVolume()}

        def get_position_orientation(self):
            return torch.tensor([8.43, -1.75, 1.15]), torch.tensor([0.0, 0.0, 0.0, 1.0])

    class _FakeBackend:
        torch = torch
        og = SimpleNamespace(sim=SimpleNamespace(get_physics_dt=lambda: 1.0 / 120.0))
        env = SimpleNamespace(scene=None)
        deadline = SimpleNamespace(check=lambda **k: None)
        robot = None

        def _collision_vertices(self, obj):
            return np.array([
                [-0.12, -0.12, -0.049], [0.12, -0.12, -0.049], [-0.12, 0.12, -0.049], [0.12, 0.12, -0.049],
                [-0.12, -0.12,  0.049], [0.12, -0.12,  0.049], [-0.12, 0.12,  0.049], [0.12, 0.12,  0.049],
            ], dtype=float)

        def _inside_support_centers(self, held, target, volume, centers, offset, payload, check, **kw):
            # Support ray hits lower rack at z=0.959 -> normal clearance (+0.02534) gives z=1.03334
            return [[8.43, -1.75, 0.959 + 0.049 + 0.02534]]

        def _inside_pose_overlap_ranker(self, held, assembly):
            def score(pos, quat):
                # Real oven two-rack geometry: lower rack top at z=0.959, upper rack bottom at z=1.064.
                z_bot = float(pos[2]) - 0.049
                z_top = float(pos[2]) + 0.049
                return 0 if (z_bot >= 0.959 and z_top <= 1.064) else 1
            return score

        def _inside_overlap_ranker(self, assembly):
            return lambda c, e: 0

    res = select_inside_release(_FakeBackend(), _FakeHeld(), _FakeTarget(), [])
    assert res["proposal_overlap_score"] == 0
    assert res["tight_headroom_clearance_m"] == pytest.approx(0.003)
    assert float(res["pose"][0][2]) + 0.049 < 1.064
