"""Historical GT regressions and current RGB boundary, not simulator acceptance."""
import copy
import hashlib
import json
from pathlib import Path
import tempfile
from types import SimpleNamespace, ModuleType
import unittest
from unittest.mock import Mock, patch

import numpy as np

from manipulation_agent.contracts import SkillError
from manipulation_agent.runtime.deadline import EpisodeDeadline
from manipulation_agent.executors.omnigibson_rgb import RGBBackend
from manipulation_agent.executors.omnigibson_backend import OmniGibsonBackend
from manipulation_agent.observations.rig import DIRECTIONS
from manipulation_agent.records import Recorder
from manipulation_agent.runtime.vision_harness import VisionHarness


class Tensor:
    """Only the tensor operations used by capture and GT map conversion."""
    def __init__(self, value): self.value = np.asarray(value)
    def clone(self): return Tensor(self.value.copy())
    def detach(self): return self
    def cpu(self): return self
    def numpy(self): return self.value
    def tolist(self): return self.value.tolist()
    def __getitem__(self, key):
        value = self.value[key]
        return value.item() if np.ndim(value) == 0 else Tensor(value)


class GTBackendTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.output = Path(folder.name)/'episode'

    def backend(self, *, blocked=False):
        self.output.mkdir(exist_ok=True)
        b = RGBBackend.__new__(RGBBackend)
        b.output = self.output
        b.steps = b.capture_index = 0
        b.navigation_distance = 0.
        b.deadline = EpisodeDeadline()
        b.ideal_carry = True
        b.record_video = False
        b.video = None
        b.video_render_stride, b.video_render_flushes = 2, 4
        b.image_size, b.rgb_jpeg_quality, b.rig_radius, b.rig_height = 8, 92, .35, 1.8
        b.rig_pitch_degrees = 35.
        b.image_files, b.current_frames = {}, {}
        import torch
        from manipulation_agent.executors.local_manipulation import LocalLimits
        b.local_limits=LocalLimits()
        b._position = torch.tensor([-1., 0., 0.])
        b._orientation = torch.tensor([0., 0., 0., 1.])
        b.robot = SimpleNamespace(
            get_position_orientation=lambda: (b._position, b._orientation),
            get_joint_positions=lambda: torch.tensor([0., 0.]), sensors={})
        b.torch = torch
        b.og = SimpleNamespace(sim=SimpleNamespace(get_sim_step_dt=lambda: 1/30, current_time_step_index=16, current_time=.125))
        occupancy = np.full((60, 60), 255, dtype=np.uint8)
        occupancy[:, 30] = 0
        if not blocked:
            occupancy[35:41, 30] = 255  # Route must go through this doorway.
        trav = SimpleNamespace(floor_heights=[0.], map_resolution=.1,
            floor_map=[torch.tensor(occupancy)], _erode_trav_map=lambda x,**kw: x,
            world_to_map=lambda xy:torch.flip((xy/.1+30).int(),dims=(0,)),
            map_to_world=lambda cells:torch.flip((cells-30)*.1,dims=(cells.dim()-1,)))
        def native_path(floor,start,end,entire_path,robot):
            path=torch.stack([start,torch.tensor([-.5,.8]),torch.tensor([.5,.8]),end])
            return path,torch.linalg.norm(path[1:]-path[:-1],dim=1).sum()
        trav.get_shortest_path=Mock(side_effect=native_path)
        b.env = SimpleNamespace(scene=SimpleNamespace(trav_map=trav, objects=[]))
        b._ground = Mock(return_value=(None, torch.tensor([1., 0., 0.]),
                                       {'object': 'PRIVATE_OBJECT', 'world_point': [1., 0., 0.]}))
        b.rig = {v: SimpleNamespace(name='camera_'+v,
                 get_position_orientation=lambda: (b._position, b._orientation)) for v in DIRECTIONS}
        b._sensor_intrinsics = {v: Tensor([[4., 0., 4.], [0., 4., 4.], [0., 0., 1.]]) for v in DIRECTIONS}
        b._sensor_packets = {v: ({'depth_linear': Tensor(np.ones((8, 8)))}, {}) for v in DIRECTIONS}
        b._render_rgb_views = Mock(side_effect=lambda **_: {
            v: np.full((8, 8, 3), b.steps*10+i, dtype=np.uint8) for i, v in enumerate(DIRECTIONS)})
        b._video_frame = Mock()
        def execute(points,yaw,max_steps):
            b._position=torch.tensor([*points[-1],0.]);b.steps+=1
            return {'actual_path_distance_m':1.,'nav_status':'endpoint_applied','steps':1,'motion_steps':1}
        b._execute_base_path=Mock(side_effect=execute)
        def turn(degrees, max_steps):
            b.steps += 1
            return {'steps': 1}
        b._turn = turn
        return b

    def test_default_scene_config_and_cleanup_use_base_adapter(self):
        b = self.backend()
        original = {'scene': {'type': 'InteractiveTraversableScene', 'scene_model': 'fixture'}}
        with patch.object(OmniGibsonBackend, '_config', return_value=copy.deepcopy(original)):
            self.assertEqual(b._config('fixture', 0, 100), original)
        with patch.object(OmniGibsonBackend, 'close') as close:
            b.close()
            close.assert_called_once_with()

    def test_native_pathfinder_owns_route_and_private_provenance(self):
        b=self.backend()
        target=SimpleNamespace(get_position_orientation=lambda:(b.torch.tensor([2.,0.,1.]),None))
        result=b._navigate(target,700,for_manipulation=True)
        b.env.scene.trav_map.get_shortest_path.assert_called_once()
        self.assertEqual(result['strategy'],'omnigibson_native_shortest_path')
        route,yaw,limit=b._execute_base_path.call_args.args
        self.assertEqual(limit,700)
        self.assertLessEqual(float(b.torch.linalg.norm(b.torch.tensor(route[-1])-b.torch.tensor([2.,0.]))),1.4)
        record=json.loads((self.output/'navigation_plans.jsonl').read_text())
        self.assertEqual(record['audience'],'executor_private')
        self.assertFalse(record['dynamic_collision_check'])

    def test_closest_walkable_cell_is_used_only_when_none_is_within_reach(self):
        b=self.backend()
        # The walkable map ends at x=2.95: 1.65 m from this target, beyond the 1.4 m reach.
        target=SimpleNamespace(get_position_orientation=lambda:(b.torch.tensor([4.6,0.,1.]),None))
        b._local_operation=SimpleNamespace(reach_m=b.local_limits.reach_m,admit_pose=lambda pose:None)
        result=b._navigate(target,700,for_manipulation=True)
        route=b._execute_base_path.call_args.args[0]
        distance=float(b.torch.linalg.norm(b.torch.tensor(route[-1])-b.torch.tensor([4.6,0.])))
        self.assertGreater(distance,b.local_limits.reach_m)
        self.assertLess(distance,1.65+2*.1)
        self.assertGreaterEqual(b._local_operation.reach_m,distance)
        self.assertLessEqual(b._local_operation.reach_m,b.local_limits.fallback_reach_m)
        self.assertEqual(result['nav_status'],'approached')
        record=json.loads((self.output/'navigation_plans.jsonl').read_text())
        # The record keeps the closest cell's distance; the endpoint may be one cell farther.
        self.assertLessEqual(record['reach_fallback_m'],distance)
        self.assertGreater(record['reach_fallback_m'],distance-.11)

    def test_reach_fallback_is_bounded_and_absent_for_reachable_targets(self):
        b=self.backend()
        far=SimpleNamespace(get_position_orientation=lambda:(b.torch.tensor([5.5,0.,1.]),None))
        with self.assertRaises(SkillError) as failure:b._navigate(far,700,for_manipulation=True)
        self.assertEqual(failure.exception.code,'navigation_unreachable')
        b._execute_base_path.assert_not_called()
        near=SimpleNamespace(get_position_orientation=lambda:(b.torch.tensor([2.,0.,1.]),None))
        b._local_operation=SimpleNamespace(reach_m=b.local_limits.reach_m,admit_pose=lambda pose:None)
        b._navigate(near,700,for_manipulation=True)
        self.assertEqual(b._local_operation.reach_m,b.local_limits.reach_m)
        self.assertIsNone(json.loads((self.output/'navigation_plans.jsonl').read_text().splitlines()[-1])['reach_fallback_m'])

    def test_disconnected_target_has_no_remote_effect(self):
        b=self.backend(blocked=True)
        target=SimpleNamespace(get_position_orientation=lambda:(b.torch.tensor([2.,0.,1.]),None))
        with self.assertRaises(SkillError):b._navigate(target,700,for_manipulation=True)
        b._execute_base_path.assert_not_called()
        self.assertEqual(b.steps,0)

    def test_disconnected_floor_click_is_not_replaced_by_a_nearby_point(self):
        from manipulation_agent.executors.compat.native_astar import astar
        b=self.backend(blocked=True)
        trav=b.env.scene.trav_map
        def route(floor,start,end,**kwargs):
            path=astar(trav.floor_map[floor],tuple(trav.world_to_map(start).tolist()),
                       tuple(trav.world_to_map(end).tolist()))
            return (None,None) if path is None else (trav.map_to_world(path),1.)
        trav.get_shortest_path.side_effect=route
        target=SimpleNamespace(get_position_orientation=lambda:(b.torch.tensor([2.,0.,0.]),None))
        with self.assertRaises(SkillError):b._navigate(target,700)
        b._execute_base_path.assert_not_called()

    def test_floor_click_on_an_unwalkable_cell_moves_beside_it_and_reports_approach(self):
        b=self.backend()
        # The walkable map ends at x=2.95; this floor spot lies 0.35 m past it.
        target=SimpleNamespace(get_position_orientation=lambda:(b.torch.tensor([3.3,0.,0.]),None))
        result=b._navigate(target,700)
        route=b._execute_base_path.call_args.args[0]
        distance=float(b.torch.linalg.norm(b.torch.tensor(route[-1])-b.torch.tensor([3.3,0.])))
        self.assertLess(distance,.45)
        self.assertEqual(result['nav_status'],'approached')
        record=json.loads((self.output/'navigation_plans.jsonl').read_text())
        self.assertAlmostEqual(record['floor_click_snap_m'],distance,places=5)

    def test_floor_click_on_the_wall_cell_stays_on_the_start_side(self):
        b=self.backend()
        target=SimpleNamespace(get_position_orientation=lambda:(b.torch.tensor([0.02,0.,0.]),None))
        b._navigate(target,700)
        route=b._execute_base_path.call_args.args[0]
        self.assertLess(route[-1][0],0.)

    def test_adjusted_floor_point_stays_on_clicked_side(self):
        import cv2
        b = self.backend()
        trav = b.env.scene.trav_map
        # The baseline doorway connects the two sides. The nearest free cell to
        # this indoor click is outside, but there is also a local indoor stance.
        trav.floor_map[0][20:35, 26:31] = 0
        layout = self.output / 'layout'
        layout.mkdir()
        labels = np.ones((600, 600), dtype=np.uint8)
        labels[:, 300:] = 2
        cv2.imwrite(str(layout / 'floor_insseg_0.png'), labels)
        b.env.scene.seg_map = SimpleNamespace(map_default_resolution=.01, scene_dir=str(self.output))
        target = SimpleNamespace(get_position_orientation=lambda: (b.torch.tensor([-.02, 0., 0.]), None))
        result = b._navigate(target, 700)
        self.assertEqual(result['nav_status'], 'approached')
        self.assertLess(b._position[0].item(), 0)

    def test_distant_opening_does_not_make_a_wall_snap_local(self):
        b = self.backend(blocked=True)
        # Without room labels, walking to the nearer opposite cell requires
        # going all the way to the top edge and back.
        trav = b.env.scene.trav_map
        trav.floor_map[0][20:40, 26:31] = 0
        trav.floor_map[0][:2, 30] = 255
        target = SimpleNamespace(get_position_orientation=lambda: (b.torch.tensor([.06, 0., 0.]), None))
        result = b._navigate(target, 700)
        self.assertEqual(result['nav_status'], 'approached')
        self.assertLess(b._position[0].item(), 0)

    def test_no_local_stance_in_clicked_room_leaves_robot_in_place(self):
        b = self.backend()
        target = SimpleNamespace(get_position_orientation=lambda: (b.torch.tensor([.02, 0., 0.]), None))
        def room_labels(scene, xy, floor):
            rooms = b.torch.ones(len(xy), dtype=b.torch.int64)
            rooms[0] = 2  # Only the unwalkable click is in this room.
            return rooms
        with patch('manipulation_agent.executors.omnigibson_rgb.fine_room_of_points', side_effect=room_labels):
            with self.assertRaisesRegex(SkillError, 'another visible floor point'):
                b._navigate(target, 700)
        b._execute_base_path.assert_not_called()

    def test_explicit_walkable_floor_across_wall_still_uses_doorway(self):
        b = self.backend()
        target = SimpleNamespace(get_position_orientation=lambda: (b.torch.tensor([.25, 0., 0.]), None))
        result = b._navigate(target, 700)
        self.assertEqual(result['nav_status'], 'reached')
        self.assertAlmostEqual(b._position[0].item(), .25)
        self.assertIsNone(json.loads((self.output/'navigation_plans.jsonl').read_text())['floor_click_snap_m'])

    def test_floor_click_far_inside_unwalkable_area_is_refused(self):
        b=self.backend()
        # 2.55 m past the walkable map edge, beyond the 2.0 m limit.
        target=SimpleNamespace(get_position_orientation=lambda:(b.torch.tensor([5.5,0.,0.]),None))
        with self.assertRaises(SkillError) as failure:b._navigate(target,700)
        self.assertEqual(failure.exception.code,'navigation_unreachable')
        b._execute_base_path.assert_not_called()

    def test_applied_endpoint_without_arrival_reports_incomplete(self):
        b=self.backend()
        b._execute_base_path=Mock(return_value={'actual_path_distance_m':0.,'nav_status':'endpoint_applied'})
        target=SimpleNamespace(get_position_orientation=lambda:(b.torch.tensor([2.,0.,0.]),None))
        self.assertEqual(b._navigate(target,700)['nav_status'],'incomplete')
        target=SimpleNamespace(get_position_orientation=lambda:(b.torch.tensor([3.3,0.,0.]),None))
        self.assertEqual(b._navigate(target,700)['nav_status'],'incomplete')

    def test_capture_rejects_physics_tick_even_if_robot_and_env_counter_stand_still(self):
        b = self.backend()
        render = b._render_rgb_views.side_effect
        def render_during_physics_tick(**kwargs):
            b.og.sim.current_time_step_index += 1
            return render(**kwargs)
        b._render_rgb_views.side_effect = render_during_physics_tick
        with self.assertRaisesRegex(RuntimeError, 'Physics advanced'):
            b.observe()
        self.assertFalse((self.output / 'captures.jsonl').exists())
        row = json.loads((self.output / 'observation_capture_audit.jsonl').read_text())
        self.assertEqual((row['physics_step_before'], row['physics_step_after']), (16, 17))

    def test_default_gt_action_keeps_initialize_four_rgb_and_private_boundary(self):
        recorder = Recorder(self.output, {'backend': 'cpu_gt_fixture', 'observation_mode': 'rgb_only'})
        b = self.backend()
        with patch.object(OmniGibsonBackend, 'provenance', return_value={}):
            h = VisionHarness(b, recorder)
        self.assertTrue(recorder.run['backend']['navigation']['precomputed_walkability'])
        self.assertFalse(recorder.run['backend']['navigation']['model_visible_gt'])
        initial = h.call('initialize', {}, 'initial')
        self.assertTrue(initial['initialized'])
        self.assertEqual(b._render_rgb_views.call_count, 1)
        self.assertEqual(initial['observation']['capture']['capture_id'], 'capture-00001')
        self.assertEqual(set(h.catalog), {'initialize', 'look', 'act', 'finish', 'list_skills', 'read_skill', 'task_notes'})
        first_image = initial['observation']['images'][1]
        target = {'image_ref': first_image['image_ref'], 'point': [.5, .5]}
        action = h.call('act', {'primitive': 'navigate_to', 'target': target, 'revision': 0}, 'navigate')
        self.assertTrue(action['ok'], action)
        b._ground.assert_called_once_with(target, require_object=False, reject_particles=False)
        looked = h.call('look', {'yaw_degrees': 45, 'revision': 1}, 'look')
        self.assertTrue(looked['ok'], looked)
        for result, revision in [(initial, 0), (action, 1), (looked, 2)]:
            observation = result['observation']
            self.assertEqual(observation['revision'], revision)
            self.assertEqual([x['view'] for x in observation['images']], list(DIRECTIONS))
            self.assertEqual(observation['capture']['capture_id'], f'capture-{revision+1:05d}')
            for frame in observation['images']:
                data, _ = h.image_bytes(frame['image_ref'])
                self.assertEqual(hashlib.sha256(data).hexdigest(), frame['sha256'])
            public = json.dumps(result)
            for private in ['PRIVATE_OBJECT', 'world_point', 'static_eroded_grid', 'planned_path_distance_m', 'depth_linear']:
                self.assertNotIn(private, public)
        self.assertEqual(b._render_rgb_views.call_count, 3)
        self.assertEqual(len(h.surround.jobs), 0)
        audits = [json.loads(line) for line in (self.output/'observation_capture_audit.jsonl').read_text().splitlines()]
        self.assertTrue(all(row['no_robot_motion'] for row in audits))
        self.assertEqual(len(list((self.output/'executor_frames').glob('*.npz'))), 12)


if __name__ == '__main__':
    unittest.main()
